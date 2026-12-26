"""Regression tests for R47-3c: Stack-Descent CoS subcommands in `_cos_ps_lexer`.

Covers:
1. All 6 newly added Stack-Descent subcommands (`evolve`, `smartscripts`,
   `script`, `architect`, `memory`, `hands`) allowed via direct `fractalpus`,
   `python -m fractalpus`, and `python -m fractalpus.cli` invocations, plus
   preserved existing CoS subcommands.
2. Unsafe/disallowed shell patterns remain rejected by `_is_exempt_cos_ops_cmd`.
3. End-to-end `fractal_topology_guard.handle_payload` test verifying >= 10
   consecutive calls with the new subcommands under L1 `chief_of_staff` stay
   allowed with `unbranched_cmd_steps == 0`, while a negative control using
   `fractalpus unknown-cmd` increments and hard-blocks at step 8.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import hooks.fractal_topology_guard as ftg
from hooks.guards._cos_ps_lexer import _COS_FRACTALPUS_SUBCMDS
from hooks.guards.cos_ops import _is_exempt_cos_ops_cmd

EXISTING_24_SUBCMDS = (
    "board",
    "bus",
    "borax",
    "status",
    "version",
    "models",
    "config",
    "metrics",
    "vitals",
    "train",
    "doctor",
    "gear",
    "ship",
    "release",
    "upgrade",
    "install",
    "init",
    "capabilities",
    "fleet",
    "crosscheck",
    "watch",
    "top",
    "peer-review",
    "rsi",
)

NEW_SUBCMDS = (
    "evolve",
    "smartscripts",
    "script",
    "architect",
    "memory",
    "hands",
)

NEW_DIRECT_COMMANDS = (
    "fractalpus evolve smartscripts run merge-closeout --pr 2355",
    "fractalpus smartscripts list",
    "fractalpus script list",
    "fractalpus architect scan",
    'fractalpus memory query "smartscripts"',
    "fractalpus hands status",
)

NEW_SUBCMD_ARGS = (
    "evolve smartscripts run merge-closeout --pr 2355",
    "smartscripts list",
    "script list",
    "architect scan",
    'memory query "smartscripts"',
    "hands status",
)

EXISTING_COS_COMMANDS = (
    "fractalpus board list",
    "fractalpus bus status",
    "fractalpus ship --help",
)

UNSAFE_OR_DISALLOWED_COMMANDS = (
    "fractalpus ss list",
    "python -m fractalpus ss list",
    "python -m fractalpus.cli ss list",
    "fractalpus smartscripts list & python --version",
    "fractalpus smartscripts list&python --version",
    '& "fractalpus.exe" smartscripts list & python --version',
    '& "fractalpus.exe" ss list',
    '& "python.exe" --version',
    'fractalpus evolve smartscripts list; Invoke-Expression "Write-Host pwn"',
    "fractalpus evolve smartscripts list | Set-Content evil.txt",
    "fractalpus smartscripts list > out.txt",
    "fractalpus memory query $(whoami)",
    "fractalpus hands status; Remove-Item -Recurse -Force .",
    "fractalpus unknown-cmd",
    "python -m fractalpus unknown-cmd",
    'fractalpus architect scan; python -c "import os"',
    "fractalpus evolve smartscripts list; git push --force origin main",
)


def _make_l1_cos_payload(repo_dir: Path, art_dir: Path, cmd: str) -> dict[str, Any]:
    return {
        "cwd": str(repo_dir),
        "workspacePaths": [str(repo_dir)],
        "artifactDirectoryPath": str(art_dir),
        "level": "L1",
        "role": "chief_of_staff",
        "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
    }


def test_subcmds_regex_preserves_existing_and_adds_new_non_capturing() -> None:
    """_COS_FRACTALPUS_SUBCMDS remains non-capturing and contains the supported subcommands."""
    assert _COS_FRACTALPUS_SUBCMDS.startswith("(?:")
    assert _COS_FRACTALPUS_SUBCMDS.endswith(")")
    compiled = re.compile(_COS_FRACTALPUS_SUBCMDS)
    assert compiled.groups == 0

    tokens = set(_COS_FRACTALPUS_SUBCMDS[3:-1].split("|"))
    for subcmd in EXISTING_24_SUBCMDS:
        assert subcmd in tokens, f"Missing existing CoS subcommand: {subcmd}"
    for subcmd in NEW_SUBCMDS:
        assert subcmd in tokens, f"Missing new Stack-Descent subcommand: {subcmd}"


@pytest.mark.parametrize("cmd", NEW_DIRECT_COMMANDS)
def test_new_stack_descent_direct_commands_allowed(cmd: str) -> None:
    assert _is_exempt_cos_ops_cmd(cmd) is True


@pytest.mark.parametrize("cmd", (
    r'& "C:\Program Files\fractalpus.exe" smartscripts list',
    r"& 'C:\Program Files\python.exe' -m fractalpus smartscripts list",
    'fractalpus memory query "A & B"',
    "fractalpus smartscripts list 2>&1",
    "fractalpus smartscripts list & git status",
))
def test_powershell_ampersand_in_allowed_commands(cmd: str) -> None:
    assert _is_exempt_cos_ops_cmd(cmd) is True


@pytest.mark.parametrize("sub_args", NEW_SUBCMD_ARGS)
def test_new_stack_descent_python_module_commands_allowed(sub_args: str) -> None:
    assert _is_exempt_cos_ops_cmd(f"python -m fractalpus {sub_args}") is True
    assert _is_exempt_cos_ops_cmd(f"python -m fractalpus.cli {sub_args}") is True


@pytest.mark.parametrize("cmd", EXISTING_COS_COMMANDS)
def test_existing_cos_commands_still_allowed(cmd: str) -> None:
    assert _is_exempt_cos_ops_cmd(cmd) is True


@pytest.mark.parametrize("cmd", UNSAFE_OR_DISALLOWED_COMMANDS)
def test_unsafe_or_disallowed_commands_rejected(cmd: str) -> None:
    assert _is_exempt_cos_ops_cmd(cmd) is False


def test_handle_payload_l1_cos_allows_10_plus_new_subcmd_calls(tmp_path: Path) -> None:
    """10+ consecutive new Stack-Descent calls under L1 chief_of_staff stay allowed with 0 steps."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    art_dir = tmp_path / "art_allow"
    art_dir.mkdir()

    commands = [
        "fractalpus evolve smartscripts run merge-closeout --pr 2355",
        "fractalpus smartscripts list",
        '& "fractalpus.exe" smartscripts list',
        "fractalpus script list",
        "fractalpus architect scan",
        'fractalpus memory query "smartscripts"',
        "fractalpus hands status",
        "python -m fractalpus evolve smartscripts run merge-closeout --pr 2355",
        "python -m fractalpus.cli smartscripts list",
        "fractalpus evolve smartscripts run merge-closeout --pr 2355",
        "fractalpus hands status",
    ]
    assert len(commands) >= 10

    last_payload: dict[str, Any] = {}
    for idx, cmd in enumerate(commands, start=1):
        payload = _make_l1_cos_payload(repo_dir, art_dir, cmd)
        last_payload = payload
        resp = ftg.handle_payload(payload)
        assert resp == {"decision": "allow"}, f"Step {idx} ({cmd}) unexpectedly got: {resp}"
        reason = str(resp.get("reason", ""))
        assert "[FRACTAL-TOPOLOGY GUARD] HARD BLOCK" not in reason
        assert "[L1-EXEC GUARD]" not in reason

    state = ftg._load_l2_state(last_payload)
    assert state["unbranched_cmd_steps"] == 0


def test_handle_payload_l1_cos_blocks_unknown_cmd_at_step_8(tmp_path: Path) -> None:
    """Negative control: non-exempt command increments unbranched_cmd_steps and hard-blocks at step 8."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    art_dir = tmp_path / "art_block"
    art_dir.mkdir()

    for step in range(1, 8):
        payload = _make_l1_cos_payload(repo_dir, art_dir, "fractalpus unknown-cmd")
        resp = ftg.handle_payload(payload)
        assert resp.get("decision") == "allow", f"Step {step} should still allow, got: {resp}"
        assert ftg._load_l2_state(payload)["unbranched_cmd_steps"] == step

    step8_payload = _make_l1_cos_payload(repo_dir, art_dir, "fractalpus unknown-cmd")
    step8_resp = ftg.handle_payload(step8_payload)
    assert step8_resp.get("decision") == "deny"
    assert "HARD BLOCK" in str(step8_resp.get("reason", ""))
    assert ftg._load_l2_state(step8_payload)["unbranched_cmd_steps"] == 8
