"""Regression tests for P0: auto_sync_plugin_if_needed stamps hooks.json python executable."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fractalpus.hook_isolation_canary import (
    _has_bare_python_executable,
    audit_hooks_pure_stdlib,
)
from hooks.session_start_cells import parity_alert_cell


def _iter_hook_commands(payload: dict) -> list[str]:
    commands: list[str] = []

    def _walk_list(entries: list) -> None:
        for item in entries:
            if not isinstance(item, dict):
                continue
            cmd = item.get("command")
            if isinstance(cmd, str):
                commands.append(cmd)
            nested = item.get("hooks")
            if isinstance(nested, list):
                _walk_list(nested)

    for value in payload.values():
        if isinstance(value, list):
            _walk_list(value)
        elif isinstance(value, dict):
            for nested in value.values():
                if isinstance(nested, list):
                    _walk_list(nested)
    return commands


def _make_wheel_and_plugin(tmp_path: Path, hooks_payload: dict | None = None) -> tuple[Path, Path]:
    wheel_root = tmp_path / "wheel_plugin"
    wheel_root.mkdir(parents=True)
    (wheel_root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.4.6"}),
        encoding="utf-8",
    )
    if hooks_payload is None:
        hooks_payload = {
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": "python ./hooks/session_start.py",
                            }
                        ],
                    }
                ],
                "PreToolUse": [
                    {
                        "type": "command",
                        "command": 'python -B -c "import sys; print(sys.version)"',
                    }
                ],
            }
        }
    (wheel_root / "hooks.json").write_text(json.dumps(hooks_payload, indent=2), encoding="utf-8")

    plugin_dir = tmp_path / "plugins" / "fractalpus"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.4.5"}),
        encoding="utf-8",
    )
    return wheel_root, plugin_dir


def test_auto_sync_stamps_hooks_json_and_is_idempotent(tmp_path: Path) -> None:
    wheel_root, plugin_dir = _make_wheel_and_plugin(tmp_path)

    banner = parity_alert_cell.auto_sync_plugin_if_needed(
        plugin_dir=plugin_dir,
        wheel_version="5.4.6",
        wheel_plugin_root=wheel_root,
    )
    assert banner

    stamped_path = plugin_dir / "hooks.json"
    assert stamped_path.is_file()
    stamped_data = json.loads(stamped_path.read_text(encoding="utf-8"))
    commands = _iter_hook_commands(stamped_data)
    assert len(commands) == 2
    for cmd in commands:
        assert _has_bare_python_executable(cmd) is False
        assert f'"{sys.executable}"' in cmd

    # Re-running the stamper on already-stamped hooks.json is a no-op (idempotent).
    before = stamped_path.read_text(encoding="utf-8")
    assert parity_alert_cell._stamp_hooks_json_python_stdlib(stamped_path) is False
    assert stamped_path.read_text(encoding="utf-8") == before


def test_auto_sync_stamps_antigravity_plugin_hooks_json_schema(tmp_path: Path) -> None:
    antigravity_hooks = {
        "fractalpus-session-mission": {
            "enabled": True,
            "SessionStart": [
                {
                    "type": "command",
                    "command": "python ./hooks/session_start.py",
                    "timeout": 5,
                }
            ],
        },
        "fractalpus-pre-invocation": {
            "enabled": True,
            "PreInvocation": [
                {
                    "type": "command",
                    "command": 'python -B -c "import sys; print(sys.executable)"',
                    "timeout": 5,
                }
            ],
        },
        "fractalpus-pre-tool-use": {
            "enabled": True,
            "PreToolUse": [
                {
                    "matcher": "run_command",
                    "hooks": [
                        {
                            "type": "command",
                            "command": 'python3 -B -c "import sys; print(sys.version)"',
                            "timeout": 5,
                        }
                    ],
                },
                {
                    "matcher": "edit_file",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "py -B ./hooks/pre_tool_use_dispatcher.py",
                            "timeout": 5,
                        }
                    ],
                },
            ],
        },
    }
    wheel_root, plugin_dir = _make_wheel_and_plugin(tmp_path, hooks_payload=antigravity_hooks)

    banner = parity_alert_cell.auto_sync_plugin_if_needed(
        plugin_dir=plugin_dir,
        wheel_version="5.4.6",
        wheel_plugin_root=wheel_root,
    )
    assert banner

    stamped_path = plugin_dir / "hooks.json"
    stamped_data = json.loads(stamped_path.read_text(encoding="utf-8"))
    commands = _iter_hook_commands(stamped_data)
    assert len(commands) == 4
    expected_prefix = f'"{sys.executable}" '
    for cmd in commands:
        assert _has_bare_python_executable(cmd) is False
        assert cmd.startswith(expected_prefix), cmd

    # Idempotency on Antigravity schema.
    before = stamped_path.read_text(encoding="utf-8")
    assert parity_alert_cell._stamp_hooks_json_python_stdlib(stamped_path) is False
    assert stamped_path.read_text(encoding="utf-8") == before


def test_hooks_remain_pure_stdlib() -> None:
    hooks_dir = Path(__file__).resolve().parent.parent / "hooks"
    violations = audit_hooks_pure_stdlib(hooks_dir)
    assert violations == []


def test_auto_sync_yields_when_upgrade_lock_is_fresh(tmp_path: Path) -> None:
    wheel_root, plugin_dir = _make_wheel_and_plugin(tmp_path)
    state_dir = plugin_dir.parent / ".fractalpus-state"
    state_dir.mkdir(parents=True)
    (state_dir / f"{plugin_dir.name}.lock").write_text("12345\n", encoding="utf-8")

    banner = parity_alert_cell.auto_sync_plugin_if_needed(
        plugin_dir=plugin_dir,
        wheel_version="5.4.6",
        wheel_plugin_root=wheel_root,
    )
    assert banner == ""
    assert not (plugin_dir / "hooks.json").exists()
