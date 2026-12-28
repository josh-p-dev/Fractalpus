"""Behavioral contract tests for Exorcise Phase-4D (#3614):
Tier-1 Public CLI Surface (~15 verbs), ``fractalpus lab`` namespace,
and 100% silent backward-compatible aliases.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli(
    *args: str,
    script_mode: bool = False,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    env.pop("FRACTALPUS_CLI_DEPRECATION_HINTS", None)
    if extra_env:
        env.update(extra_env)
    cmd = (
        [sys.executable, str(REPO_ROOT / "scripts" / "fractalpus_cli.py"), *args]
        if script_mode
        else [sys.executable, "-m", "fractalpus.cli", *args]
    )
    return subprocess.run(
        cmd,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )


def _extract_listed_primary_verbs(help_text: str) -> list[str]:
    verbs: list[str] = []
    for line in help_text.splitlines():
        if line.strip().startswith("options:"):
            break
        m = re.match(r"^  ([a-z][a-z0-9-]*)\s{2,}\S", line)
        if m:
            verbs.append(m.group(1))
    return verbs


def test_root_help_stays_tier1_and_advertises_lab() -> None:
    proc = _run_cli("--help")
    assert proc.returncode == 0, proc.stderr
    verbs = _extract_listed_primary_verbs(proc.stdout)
    assert len(verbs) <= 15
    assert "lab" not in verbs
    assert "fractalpus lab --help" in proc.stdout
    assert "fractalpus --help --all" in proc.stdout


@pytest.mark.parametrize("argv", [("lab",), ("lab", "--help"), ("lab", "-h")])
def test_lab_help_lists_grouped_experimental_commands(argv: tuple[str, ...]) -> None:
    proc = _run_cli(*argv)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr.strip() == ""
    out = proc.stdout
    assert "usage: fractalpus lab <command> [options]" in out
    assert "Benchmarks & Evaluation:" in out
    assert "Ghost Hands & Media:" in out
    assert "Evolution & SmartScripts:" in out
    for expected in ("plan-council", "compose", "humanizer", "podcast", "arch-svg", "cul-backends"):
        assert expected in out, f"Expected lab command {expected!r} in `fractalpus lab --help`"


def test_lab_json_catalog_is_valid_and_grouped() -> None:
    import fractalpus.commands as cmds

    proc = _run_cli("lab", "--json")
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr.strip() == ""
    payload = json.loads(proc.stdout)
    assert payload["namespace"] == "lab"
    assert isinstance(payload["groups"], dict) and payload["groups"]
    assert isinstance(payload["commands"], list) and payload["commands"]
    assert payload["total"] == len(payload["commands"])
    assert payload["commands"] == cmds.get_lab_cli_commands()
    for entry in payload["commands"]:
        assert entry["tier"] == "lab"
        assert isinstance(entry["lab_group"], str) and entry["lab_group"]


@pytest.mark.parametrize("verb", ["compose", "plan-council", "portals", "elegance"])
def test_lab_routes_command_spec_and_fast_path_verbs(verb: str) -> None:
    proc = _run_cli("lab", verb, "--help")
    assert proc.returncode == 0, f"fractalpus lab {verb} --help failed: {proc.stderr}"
    assert proc.stderr.strip() == ""
    assert proc.stdout.strip()


def test_lab_routes_identically_via_scripts_entrypoint() -> None:
    proc_json = _run_cli("lab", "--json", script_mode=True)
    assert proc_json.returncode == 0, proc_json.stderr
    assert json.loads(proc_json.stdout)["namespace"] == "lab"

    proc_portals = _run_cli("lab", "portals", "--help", script_mode=True)
    assert proc_portals.returncode == 0, proc_portals.stderr
    assert proc_portals.stdout.strip()


def test_lab_unknown_verb_exits_two_with_helpful_stderr() -> None:
    proc = _run_cli("lab", "nonexistent-verb-xyz")
    assert proc.returncode == 2
    assert "nonexistent-verb-xyz" in proc.stderr
    assert "fractalpus lab --help" in proc.stderr


@pytest.mark.parametrize(
    "argv",
    [
        ("compose", "--help"),
        ("plan-council", "--help"),
        ("v3-status", "--json"),
        ("models", "--help"),
    ],
)
def test_legacy_and_lab_top_level_aliases_are_silent_by_default(argv: tuple[str, ...]) -> None:
    proc = _run_cli(*argv)
    assert proc.returncode == 0, f"{argv} failed (rc={proc.returncode}): {proc.stderr}"
    assert proc.stderr == "", f"Expected empty stderr for silent alias {argv}, got: {proc.stderr!r}"


def test_drop_in_command_cell_defaults_to_lab_tier_without_registry_edits(
    tmp_path: Path,
) -> None:
    cell_file = tmp_path / "toy_experiment_cmd.py"
    cell_file.write_text(
        "\n".join(
            [
                "from fractalpus.commands import CommandSpec",
                "",
                "def _handler(args):",
                "    return 0",
                "",
                "COMMAND_SPEC = CommandSpec(",
                '    name="toy-experiment",',
                '    help="A toy experimental benchmark cell.",',
                "    handler=_handler,",
                ")",
                "",
            ]
        ),
        encoding="utf-8",
    )

    probe_code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "import fractalpus.commands as cmds\n"
        "from fractalpus.commands import domain_router\n"
        "discovered = cmds.discover_commands(package_dir=Path(sys.argv[1]))\n"
        "assert 'toy-experiment' in discovered\n"
        "toy_spec = discovered['toy-experiment']\n"
        "assert toy_spec.tier == ''\n"
        "cmds.register_command(toy_spec)\n"
        "catalog = {c['name']: c for c in domain_router.get_all_cli_commands()}\n"
        "lab_names = sorted(c['name'] for c in domain_router.get_lab_cli_commands())\n"
        "print(json.dumps({'entry': catalog['toy-experiment'], 'in_lab': 'toy-experiment' in lab_names}))\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    proc = subprocess.run(
        [sys.executable, "-c", probe_code, str(tmp_path)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    entry = payload["entry"]
    assert entry["domain"] == "lab"
    assert entry["tier"] == "lab"
    assert entry["primary"] is False
    assert entry["hidden"] is True
    assert entry["preferred"] == "fractalpus lab toy-experiment"
    assert entry["lab_group"] == "Benchmarks & Evaluation"
    assert payload["in_lab"] is True
