"""Permanent cross-OS shell CI gate for ``hooks.json`` (GB-1 / #9075).

Verifies that every command in ``hooks.json`` uses portable ``cmd.exe`` + POSIX
``sh`` syntax (no POSIX-only ``command -v``, ``/dev/null``, ``exec ``, or
``{ `` brace groups) and actually executes cleanly through the host's native
shell (``cmd.exe /c`` on Windows, ``sh -c`` on Linux/macOS).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"

POSIX_ONLY_TOKENS: tuple[str, ...] = (
    "command -v",
    "/dev/null",
    "exec ",
    "{ ",
)


def _iter_hook_commands(config: dict[str, Any]) -> list[tuple[str, str]]:
    """Collect ``(section_name, command)`` pairs from every entry in ``hooks.json``."""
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


def _load_hooks_json() -> dict[str, Any]:
    raw_bytes = HOOKS_JSON_PATH.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf"), "hooks.json must be UTF-8 without BOM"
    data = json.loads(raw_bytes.decode("utf-8"))
    assert isinstance(data, dict)
    return data


def _run_in_native_shell(command: str, stdin_payload: str) -> subprocess.CompletedProcess[str]:
    if sys.platform == "win32":
        shell_cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/c", command]
    else:
        shell_cmd = ["sh", "-c", command]
    return subprocess.run(
        shell_cmd,
        input=stdin_payload,
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def test_hooks_json_has_no_posix_only_shell_tokens() -> None:
    config = _load_hooks_json()
    commands = _iter_hook_commands(config)
    assert commands, "Expected at least one hook command in hooks.json"

    violations: list[str] = []
    for section_name, cmd in commands:
        for token in POSIX_ONLY_TOKENS:
            if token in cmd:
                violations.append(f"{section_name}: found forbidden token {token!r} in {cmd!r}")
    assert not violations, "\n".join(violations)


@pytest.mark.parametrize(
    ("section_name", "payload"),
    [
        ("fractalpus-pre-invocation", "{}"),
        ("fractalpus-pre-tool-use", "{}"),
        (
            "fractalpus-pre-tool-use",
            json.dumps(
                {
                    "tool_name": "read_file",
                    "tool_input": {"Path": "README" + ".md"},
                }
            ),
        ),
    ],
)
def test_hooks_json_commands_execute_in_native_shell(section_name: str, payload: str) -> None:
    config = _load_hooks_json()
    matches = [cmd for name, cmd in _iter_hook_commands(config) if name == section_name]
    assert matches, f"Expected at least one command for section {section_name!r}"

    proc = _run_in_native_shell(matches[0], payload)
    assert proc.returncode == 0, (
        f"Native shell execution failed for {section_name!r} "
        f"(rc={proc.returncode}): stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    stdout_text = (proc.stdout or "").strip()
    if stdout_text:
        parsed = json.loads(stdout_text)
        assert isinstance(parsed, dict), f"Expected JSON object from {section_name!r}, got {parsed!r}"
