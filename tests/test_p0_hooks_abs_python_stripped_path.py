"""Tests for absolute sys.executable stamping in installed hooks.json and stripped-PATH canary."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

from fractalpus.commands.cli_cells._upgrade_github_helpers import (
    _stamp_installed_hooks_json_python,
)
from fractalpus.doctor_cells.hooks_canary import CELL_CHECKS
from fractalpus.hook_isolation_canary import (
    run_stripped_path_hook_canary,
    stripped_path_env,
)
from fractalpus.local_self_upgrade import stamp_installed_hooks_json_python

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _iter_hook_commands(data: dict) -> list[str]:
    commands: list[str] = []
    for entry in data.values():
        if not isinstance(entry, dict):
            continue
        for value in entry.values():
            if not isinstance(value, list):
                continue
            for item in value:
                if not isinstance(item, dict):
                    continue
                if isinstance(item.get("command"), str):
                    commands.append(item["command"])
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for sub in nested:
                        if isinstance(sub, dict) and isinstance(sub.get("command"), str):
                            commands.append(sub["command"])
    return commands


def test_stamp_installed_hooks_json_rewrites_bare_python_and_is_idempotent(tmp_path: Path) -> None:
    repo_hooks = _REPO_ROOT / "hooks.json"
    original_repo_bytes = repo_hooks.read_bytes()

    installed_hooks = tmp_path / "installed" / "hooks.json"
    installed_hooks.parent.mkdir(parents=True)
    installed_hooks.write_bytes(original_repo_bytes)

    first = stamp_installed_hooks_json_python(installed_hooks, python_exe=sys.executable)
    assert first["ok"] is True
    assert first["changed"] is True
    assert first["stamped_count"] > 0

    stamped_bytes = installed_hooks.read_bytes()
    stamped_data = json.loads(stamped_bytes.decode("utf-8"))
    commands = _iter_hook_commands(stamped_data)
    assert commands
    expected_prefix = f'"{sys.executable}" '
    for cmd in commands:
        assert cmd.startswith(expected_prefix), f"unexpected command prefix: {cmd!r}"

    # Idempotency: re-running stamping produces identical bytes with zero rewrites.
    second = stamp_installed_hooks_json_python(installed_hooks, python_exe=sys.executable)
    assert second["ok"] is True
    assert second["changed"] is False
    assert second["stamped_count"] == 0
    assert installed_hooks.read_bytes() == stamped_bytes

    # Repo hooks.json must remain untouched and portable.
    assert repo_hooks.read_bytes() == original_repo_bytes
    repo_commands = _iter_hook_commands(json.loads(original_repo_bytes.decode("utf-8")))
    assert all(cmd.startswith("python ") for cmd in repo_commands)


def test_stamp_installed_hooks_json_handles_python3_flags_and_spaces(tmp_path: Path) -> None:
    manifest = {
        "hook-a": {
            "enabled": True,
            "SessionStart": [
                {"type": "command", "command": "python ./hooks/session_start.py"},
                {"type": "command", "command": "python3 -I -S -B ./hooks/pre_invocation_dispatcher.py"},
            ],
        },
        "hook-b": {
            "enabled": True,
            "PreToolUse": [
                {
                    "matcher": "run_command",
                    "hooks": [
                        {"type": "command", "command": "python -B ./hooks/pre_tool_use_dispatcher.py"},
                    ],
                }
            ],
        },
    }

    for sample_exe in (
        r"C:\Program Files\Python 312\python.exe",
        "/opt/My Python/bin/python3",
    ):
        hooks_file = tmp_path / f"hooks_{abs(hash(sample_exe))}.json"
        hooks_file.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

        res1 = stamp_installed_hooks_json_python(hooks_file, python_exe=sample_exe)
        assert res1["ok"] is True
        assert res1["changed"] is True
        assert res1["stamped_count"] == 3

        updated_text = hooks_file.read_text(encoding="utf-8")
        cmds = _iter_hook_commands(json.loads(updated_text))
        assert cmds == [
            f'"{sample_exe}" ./hooks/session_start.py',
            f'"{sample_exe}" -I -S -B ./hooks/pre_invocation_dispatcher.py',
            f'"{sample_exe}" -B ./hooks/pre_tool_use_dispatcher.py',
        ]

        res2 = stamp_installed_hooks_json_python(hooks_file, python_exe=sample_exe)
        assert res2["ok"] is True
        assert res2["changed"] is False
        assert res2["stamped_count"] == 0
        assert hooks_file.read_text(encoding="utf-8") == updated_text


def test_upgrade_github_helpers_reuses_stamping_helper(tmp_path: Path) -> None:
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(
        json.dumps(
            {
                "sample": {
                    "enabled": True,
                    "SessionStart": [
                        {"type": "command", "command": "python ./hooks/session_start.py"}
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    res = _stamp_installed_hooks_json_python(hooks_file, python_exe=sys.executable)
    assert res["ok"] is True
    assert res["stamped_count"] == 1
    assert _stamp_installed_hooks_json_python(hooks_file, python_exe=sys.executable)["changed"] is False


def _make_minimal_plugin(plugin_dir: Path, command: str) -> Path:
    hooks_dir = plugin_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "noop_hook.py").write_text(
        "import json, sys\n"
        "_ = sys.stdin.read()\n"
        "print(json.dumps({'decision': 'allow'}))\n",
        encoding="utf-8",
    )
    hooks_json = plugin_dir / "hooks.json"
    hooks_json.write_text(
        json.dumps(
            {
                "noop-hook": {
                    "enabled": True,
                    "PreToolUse": [
                        {
                            "matcher": "run_command",
                            "hooks": [{"type": "command", "command": command}],
                        }
                    ],
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return hooks_json


def test_stripped_path_canary_passes_with_stamped_hooks_json(tmp_path: Path) -> None:
    plugin_dir = tmp_path / "plugin"
    hooks_json = _make_minimal_plugin(plugin_dir, "python -I -S -B ./hooks/noop_hook.py")
    stamp = stamp_installed_hooks_json_python(hooks_json, python_exe=sys.executable)
    assert stamp["ok"] is True

    result = run_stripped_path_hook_canary(plugin_dir)
    assert result["ok"] is True, result
    assert result["checked_count"] == 1
    assert result["failed_count"] == 0
    if os.name == "nt":
        assert "System32" in result["stripped_path"]
    else:
        assert result["stripped_path"] == "/usr/bin:/bin"


def test_stripped_path_canary_fails_closed_on_missing_python(tmp_path: Path) -> None:
    stripped_path = stripped_path_env()["PATH"]
    bare_cmd = (
        "python ./hooks/noop_hook.py"
        if shutil.which("python", path=stripped_path) is None
        else "python-nonexistent-stripped-canary ./hooks/noop_hook.py"
    )
    plugin_dir = tmp_path / "bare_plugin"
    _make_minimal_plugin(plugin_dir, bare_cmd)

    result = run_stripped_path_hook_canary(plugin_dir)
    assert result["ok"] is False
    assert result["checked_count"] == 1
    assert result["failed_count"] == 1
    assert result["results"][0]["exit_code"] != 0


def test_doctor_stripped_path_canary_check(tmp_path: Path) -> None:
    check_fn = CELL_CHECKS["hooks.stripped_path_canary"]

    skipped = check_fn(tmp_path, {})
    assert skipped["status"] == "ok"

    plugins_dir = tmp_path / "plugins"
    plugin_dir = plugins_dir / "fractalpus"
    hooks_json = _make_minimal_plugin(plugin_dir, "python ./hooks/noop_hook.py")
    stamp_installed_hooks_json_python(hooks_json, python_exe=sys.executable)

    passed = check_fn(tmp_path, {"plugins_dir": plugins_dir})
    assert passed["status"] == "ok", passed

    hooks_json.write_text(
        json.dumps(
            {
                "broken": {
                    "enabled": True,
                    "SessionStart": [
                        {"type": "command", "command": "python-nonexistent-stripped-canary ./hooks/noop_hook.py"}
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    failed = check_fn(tmp_path, {"plugins_dir": plugins_dir})
    assert failed["status"] == "error"
