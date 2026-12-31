"""Tests for rewriting all five Fractalpus hooks.json sections to direct native binary."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.native_cutover_cmd import register_parser
from fractalpus.native_cutover.hooks_rewriter import (
    _PYTHON_DISPATCHERS,
    NATIVE_HOOK_SECTIONS,
    PRESERVED_PYTHON_HOOK_SECTIONS,
    VALID_HOOK_SUBCOMMANDS,
    _is_owned_native_command,
    _is_owned_python_dispatcher_command,
    _is_owned_shim_command,
    detect_hooks_mode,
    format_native_hook_command,
    render_hooks_config,
    rewrite_hooks_json,
)

EXPECTED_SECTIONS: dict[str, tuple[str, str]] = {
    "fractalpus-pre-tool-use": ("pre-tool-use", "./hooks/pre_tool_use_dispatcher.py"),
    "fractalpus-pre-invocation": ("pre-invocation", "./hooks/pre_invocation_dispatcher.py"),
    "fractalpus-post-tool-use": ("post-tool-use", "./hooks/post_tool_use_dispatcher.py"),
    "fractalpus-session-mission": ("session-start", "./hooks/session_start.py"),
    "fractalpus-session-end-octopus": ("stop", "./hooks/session_end_octopus_hook.py"),
}


def _make_wrapper_hooks_config() -> dict[str, Any]:
    config: dict[str, Any] = {}
    for section_name, (_event, script_rel) in EXPECTED_SECTIONS.items():
        script_name = Path(script_rel).name
        config[section_name] = {
            "hooks": [
                {
                    "type": "command",
                    "command": (
                        f'python -B -c "import runpy, sys; '
                        f"sys.argv = ['hooks/{script_name}']; "
                        f"runpy.run_path('hooks/{script_name}', run_name='__main__')\""
                    ),
                }
            ]
        }
    config["custom-user-hook"] = {
        "hooks": [{"type": "command", "command": "echo keep-me"}]
    }
    return config


def test_all_five_sections_in_native_hook_sections() -> None:
    assert NATIVE_HOOK_SECTIONS == EXPECTED_SECTIONS
    assert PRESERVED_PYTHON_HOOK_SECTIONS == {}
    for event, script_rel in EXPECTED_SECTIONS.values():
        assert event in VALID_HOOK_SUBCOMMANDS
        assert _PYTHON_DISPATCHERS[event] == script_rel


def test_session_mission_guards_removed() -> None:
    assert _is_owned_native_command(
        "/opt/bin/fractalpus-native hooks session-start # fractalpus-session-mission"
    )
    assert _is_owned_shim_command(
        "python ./hooks/native_hook_shim.py session-start # fractalpus-session-mission"
    )
    assert _is_owned_python_dispatcher_command(
        "python ./hooks/session_start.py # fractalpus-session-mission"
    )


@pytest.mark.parametrize("section_name,spec", list(EXPECTED_SECTIONS.items()))
def test_recognizes_direct_and_wrapper_python_commands(
    section_name: str,
    spec: tuple[str, str],
) -> None:
    _event, script_rel = spec
    script_name = Path(script_rel).name
    assert _is_owned_python_dispatcher_command(f"python {script_rel}"), section_name
    assert _is_owned_python_dispatcher_command(
        f'python -B -c "import runpy; runpy.run_path(\'hooks/{script_name}\')"'
    ), section_name


def test_native_direct_rewrites_all_five_wrapper_events_posix(tmp_path: Path) -> None:
    hooks_path = tmp_path / "hooks.json"
    hooks_path.write_text(json.dumps(_make_wrapper_hooks_config()), encoding="utf-8")

    posix_bin = "/usr/local/bin/fractalpus-native"
    result = rewrite_hooks_json(
        hooks_path,
        mode="native_direct",
        native_hooks_exe=posix_bin,
    )
    assert result.ok is True
    assert result.commands_rewritten == 5

    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    for section_name, (event, _script_rel) in EXPECTED_SECTIONS.items():
        cmd = data[section_name]["hooks"][0]["command"]
        assert cmd == f"{posix_bin} hooks {event}"
        assert "python" not in cmd.lower()

    assert data["custom-user-hook"]["hooks"][0]["command"] == "echo keep-me"

    detected = detect_hooks_mode(hooks_path)
    assert detected["mode"] == "native_direct"
    assert detected["native_command_count"] == 5
    assert detected["python_command_count"] == 0


def test_native_direct_prefers_windows_windowless_sibling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    native_exe = bin_dir / "fractalpus-native.exe"
    nativew_exe = bin_dir / "fractalpus-nativew.exe"
    native_exe.write_bytes(b"")
    nativew_exe.write_bytes(b"")

    monkeypatch.setattr("fractalpus.native_cutover.hooks_rewriter.sys.platform", "win32")

    for event, _script_rel in EXPECTED_SECTIONS.values():
        cmd = format_native_hook_command(native_exe, event, platform="win32")
        assert cmd == f"{nativew_exe} hooks {event}"
        assert "python" not in cmd.lower()


def test_python_fallback_roundtrip_all_five_events(tmp_path: Path) -> None:
    hooks_path = tmp_path / "hooks.json"
    hooks_path.write_text(json.dumps(_make_wrapper_hooks_config()), encoding="utf-8")

    posix_bin = "/usr/local/bin/fractalpus-native"
    r_native = rewrite_hooks_json(
        hooks_path,
        mode="native_direct",
        native_hooks_exe=posix_bin,
    )
    assert r_native.ok is True
    assert r_native.commands_rewritten == 5

    r_py = rewrite_hooks_json(
        hooks_path,
        mode="python_fallback",
        python_exe="python3",
    )
    assert r_py.ok is True
    assert r_py.commands_rewritten == 5

    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    for section_name, (_event, script_rel) in EXPECTED_SECTIONS.items():
        cmd = data[section_name]["hooks"][0]["command"]
        assert cmd == f"python3 {script_rel}"

    detected = detect_hooks_mode(hooks_path)
    assert detected["mode"] == "python_fallback"
    assert detected["python_command_count"] == 5
    assert detected["native_command_count"] == 0


def test_render_hooks_config_does_not_mutate_input() -> None:
    base = _make_wrapper_hooks_config()
    rendered = render_hooks_config(
        base,
        mode="native_direct",
        native_hooks_exe="/opt/fractalpus-native",
    )
    assert "python" in base["fractalpus-session-mission"]["hooks"][0]["command"].lower()
    assert (
        rendered["fractalpus-session-mission"]["hooks"][0]["command"]
        == "/opt/fractalpus-native hooks session-start"
    )


def test_native_cutover_cmd_parser_sanity() -> None:
    root_parser = argparse.ArgumentParser()
    subparsers = root_parser.add_subparsers(dest="command")
    register_parser(subparsers)

    parsed_activate = root_parser.parse_args(
        ["native-cutover", "activate", "--mode", "native_direct", "--json"]
    )
    assert parsed_activate.native_cutover_subcommand == "activate"
    assert parsed_activate.mode == "native_direct"
    assert parsed_activate.json is True

    parsed_status = root_parser.parse_args(["native-cutover", "status", "--json"])
    assert parsed_status.native_cutover_subcommand == "status"
    assert parsed_status.json is True
