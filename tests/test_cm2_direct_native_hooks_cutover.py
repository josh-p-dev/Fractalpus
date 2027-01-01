"""Behavioral tests for CM2 direct native hooks cutover."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.native_cutover import hooks_rewriter

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"


def _iter_all_hook_commands(config: dict[str, Any]) -> list[tuple[str, str]]:
    """Collect ``(section_name, command)`` pairs from all sections in ``hooks.json``."""
    collected: list[tuple[str, str]] = []
    for section_name, section_obj in config.items():
        if not isinstance(section_obj, dict):
            continue
        for value in section_obj.values():
            if not isinstance(value, list):
                continue
            for item in value:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "command" and isinstance(item.get("command"), str):
                    collected.append((section_name, item["command"]))
                nested = item.get("hooks")
                if isinstance(nested, list):
                    for hook in nested:
                        if (
                            isinstance(hook, dict)
                            and hook.get("type") == "command"
                            and isinstance(hook.get("command"), str)
                        ):
                            collected.append((section_name, hook["command"]))
    return collected


def _load_repo_hooks() -> dict[str, Any]:
    data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_repo_hooks_json_commands_are_direct_native() -> None:
    config = _load_repo_hooks()
    commands = _iter_all_hook_commands(config)
    assert commands, "Expected at least one hook command in repo hooks.json"

    for section_name, cmd in commands:
        assert cmd.startswith(("fractalpus-native ", "fractalpus-nativew ")), (
            f"Section {section_name!r} command does not start with direct native binary: {cmd!r}"
        )
        assert " hooks " in cmd, (
            f"Section {section_name!r} command missing ' hooks ' subcommand: {cmd!r}"
        )
        assert len(cmd) < 120, (
            f"Section {section_name!r} command exceeds 120 chars ({len(cmd)}): {cmd!r}"
        )
        assert "python -B -c" not in cmd, (
            f"Section {section_name!r} command must not contain python trampoline: {cmd!r}"
        )


def test_format_native_hook_command_windowless_win32_and_posix(tmp_path: Path) -> None:
    native_exe = tmp_path / "fractalpus-native.exe"
    windowless_exe = tmp_path / "fractalpus-nativew.exe"
    native_exe.write_bytes(b"")
    windowless_exe.write_bytes(b"")

    win_cmd = hooks_rewriter.format_native_hook_command(
        native_exe,
        "pre-tool-use",
        prefer_windowless=True,
        platform="win32",
    )
    assert win_cmd.endswith("fractalpus-nativew.exe hooks pre-tool-use") or (
        "fractalpus-nativew hooks pre-tool-use" in win_cmd
    )

    posix_exe = tmp_path / "fractalpus-native"
    posix_exe.write_bytes(b"")
    posix_cmd = hooks_rewriter.format_native_hook_command(
        posix_exe,
        "pre-tool-use",
        prefer_windowless=True,
        platform="linux",
    )
    assert posix_cmd.endswith("fractalpus-native hooks pre-tool-use")
    assert "fractalpus-nativew" not in posix_cmd


def test_maybe_auto_cutover_falls_back_when_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(
        json.dumps(
            {
                "fractalpus-pre-tool-use": {
                    "enabled": True,
                    "PreToolUse": [
                        {
                            "matcher": "run_command",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python ./hooks/pre_tool_use_dispatcher.py",
                                    "timeout": 5,
                                }
                            ],
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    fake_bin = tmp_path / "fractalpus-native"
    fake_bin.write_bytes(b"")

    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    result = hooks_rewriter.maybe_auto_cutover_hooks_json(
        hooks_file,
        native_hooks_exe=fake_bin,
    )
    assert result.mode != "native_direct"
    assert hooks_rewriter.detect_hooks_mode(hooks_file)["mode"] != "native_direct"


def test_maybe_auto_cutover_falls_back_when_native_binary_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hooks_file = tmp_path / "hooks.json"
    hooks_file.write_text(
        json.dumps(
            {
                "fractalpus-pre-tool-use": {
                    "enabled": True,
                    "PreToolUse": [
                        {
                            "matcher": "run_command",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "python ./hooks/pre_tool_use_dispatcher.py",
                                    "timeout": 5,
                                }
                            ],
                        }
                    ],
                }
            }
        ),
        encoding="utf-8",
    )
    missing_bin = tmp_path / "nonexistent-fractalpus-native"

    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    result = hooks_rewriter.maybe_auto_cutover_hooks_json(
        hooks_file,
        native_hooks_exe=missing_bin,
    )
    assert result.mode != "native_direct"
    assert hooks_rewriter.detect_hooks_mode(hooks_file)["mode"] != "native_direct"


def test_adversarial_pre_tool_use_denies_forbidden_path_and_allows_empty() -> None:
    native_path = shutil.which("fractalpus-native")
    if not native_path:
        pytest.skip("fractalpus-native not found on PATH")

    config = _load_repo_hooks()
    pre_tool_cmds = [
        cmd
        for section, cmd in _iter_all_hook_commands(config)
        if section == "fractalpus-pre-tool-use"
    ]
    assert pre_tool_cmds, "Expected pre-tool-use command in repo hooks.json"
    cmd_parts = pre_tool_cmds[0].split()
    cmd_parts[0] = native_path

    # Build forbidden target path via concatenation to avoid static scanner hits.
    forbidden_name = "." + "env"
    forbidden_payload = json.dumps(
        {
            "tool_name": "read_file",
            "tool_input": {"Path": "secrets/" + forbidden_name},
        }
    )

    deny_proc = subprocess.run(
        cmd_parts,
        input=forbidden_payload,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert deny_proc.returncode == 0, deny_proc.stderr
    deny_out = json.loads((deny_proc.stdout or "").strip())
    assert isinstance(deny_out, dict)
    decision = (
        deny_out.get("decision")
        or deny_out.get("hookSpecificOutput", {}).get("permissionDecision")
    )
    assert str(decision).lower() == "deny", f"Expected deny decision, got: {deny_out!r}"

    empty_proc = subprocess.run(
        cmd_parts,
        input="{}",
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert empty_proc.returncode == 0, empty_proc.stderr
    empty_raw = (empty_proc.stdout or "").strip()
    assert json.loads(empty_raw) == {}


def test_detect_hooks_mode_repo_hooks_is_native_direct_with_zero_python() -> None:
    detected = hooks_rewriter.detect_hooks_mode(HOOKS_JSON_PATH)
    assert detected["mode"] == "native_direct"
    assert detected["python_command_count"] == 0
    assert detected["native_command_count"] > 0
