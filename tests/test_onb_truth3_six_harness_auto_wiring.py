"""ONB-TRUTH-3: Unmocked 6-harness auto-wiring verification tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import tomllib

from fractalpus.capability_discovery import (
    BRIDGE_START,
    analyze_primitive_gaps,
    export_harness_bridges,
    probe_environment,
)
from fractalpus.commands.harness_cmd import cmd_harness, register_parser
from fractalpus.connect_bridge import SUPPORTED_HARNESSES, detect_harnesses, get_adapter
from fractalpus.mcp_server.client_installer import (
    SERVER_NAME,
    SUPPORTED_CLIENTS,
    install_mcp_client,
    resolve_mcp_server_invocation,
)
from fractalpus.native_cutover.harness_hook_compiler import (
    SUPPORTED_TARGETS,
    TARGET_RELATIVE_PATHS,
    default_canonical_spec,
    sync_harnesses,
)

SIX_HARNESSES: tuple[str, ...] = (
    "antigravity",
    "claude-code",
    "codex",
    "cursor",
    "windsurf",
    "gemini-cli",
)

EXPECTED_BRIDGE_FILES: tuple[str, ...] = (
    ".codex/instructions.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".cursor/rules/fractalpus.mdc",
    ".windsurfrules",
)


def _extract_commands(payload: object) -> list[str]:
    commands: list[str] = []
    if isinstance(payload, dict):
        cmd = payload.get("command")
        if isinstance(cmd, str):
            commands.append(cmd)
        for val in payload.values():
            commands.extend(_extract_commands(val))
    elif isinstance(payload, list):
        for item in payload:
            commands.extend(_extract_commands(item))
    return commands


def test_mcp_installer_empty_path_falls_back_to_python_module(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "")
    home = tmp_path / "home"
    env = {
        "PATH": "",
        "APPDATA": str(home / "AppData" / "Roaming"),
        "XDG_CONFIG_HOME": str(home / ".config"),
    }

    command, args = resolve_mcp_server_invocation(profile="core8", platform_name="win32")
    assert command == sys.executable
    assert args == ["-m", "fractalpus", "mcp", "serve", "--profile", "core8"]
    assert "fractalpus-native" not in command.lower()

    for client in SIX_HARNESSES:
        assert client in SUPPORTED_CLIENTS
        receipt = install_mcp_client(
            client=client,
            profile="core8",
            platform_name="linux",
            home=home,
            env=env,
        )
        assert receipt["ok"] is True
        item = receipt["results"][0]
        cfg_path = Path(item["config_path"])
        assert cfg_path.is_file()

        if client == "codex":
            parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
            entry = parsed["mcp_servers"][SERVER_NAME]
        else:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
            entry = parsed[item["server_key"]][SERVER_NAME]

        assert entry["command"] == sys.executable
        assert entry["args"] == ["-m", "fractalpus", "mcp", "serve", "--profile", "core8"]
        assert "fractalpus-native" not in entry["command"].lower()


def test_mcp_installer_path_probe_order_native_then_cli_then_python(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "")
    fake_native = str(tmp_path / "fractalpus-native")
    fake_cli = str(tmp_path / "fractalpus")

    cmd_native, args_native = resolve_mcp_server_invocation(
        profile="core8",
        platform_name="linux",
        which_fn=lambda name: fake_native if name == "fractalpus-native" else fake_cli,
    )
    assert cmd_native == fake_native
    assert args_native == ["mcp", "serve", "--profile", "core8"]

    cmd_cli, args_cli = resolve_mcp_server_invocation(
        profile="core8",
        platform_name="linux",
        which_fn=lambda name: fake_cli if name == "fractalpus" else None,
    )
    assert cmd_cli == fake_cli
    assert args_cli == ["mcp", "serve", "--profile", "core8"]


def test_harness_sync_all_six_targets_real_commands_and_zero_drift(tmp_path: Path) -> None:
    import argparse

    for harness in SIX_HARNESSES:
        assert harness in SUPPORTED_TARGETS
        assert harness in TARGET_RELATIVE_PATHS

    spec = default_canonical_spec()
    for entry in spec.hooks:
        assert "hook run" not in entry.command
        assert entry.command.strip()

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    register_parser(sub)

    args_sync = parser.parse_args(["harness", "sync", "--all", "--output-dir", str(tmp_path)])
    assert int(cmd_harness(args_sync)) == 0

    for harness in SIX_HARNESSES:
        target_path = tmp_path / TARGET_RELATIVE_PATHS[harness]
        assert target_path.is_file(), f"Missing generated config for {harness}: {target_path}"
        payload = json.loads(target_path.read_text(encoding="utf-8"))
        commands = _extract_commands(payload)
        assert commands, f"No commands emitted for {harness}"
        for cmd in commands:
            assert "hook run" not in cmd, f"Invalid non-existent command in {harness}: {cmd}"

    args_check = parser.parse_args(
        ["harness", "sync", "--all", "--check", "--output-dir", str(tmp_path)]
    )
    assert int(cmd_harness(args_check)) == 0

    recheck = sync_harnesses(spec, tmp_path, all_targets=True, check=True)
    assert recheck.ok is True
    assert recheck.drifted == ()
    assert set(SIX_HARNESSES).issubset(recheck.unchanged)


def test_connect_detect_and_export_harness_bridges_cover_all_six_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PATH", "")

    for harness in SIX_HARNESSES:
        assert harness in SUPPORTED_HARNESSES
        adapter = get_adapter(harness)
        cmd = adapter.build_command("ping", executable_path=f"/bin/{harness}")
        assert cmd and cmd[0] == f"/bin/{harness}"

    detections = detect_harnesses(env={})
    detected_names = {item.harness for item in detections}
    assert set(SIX_HARNESSES).issubset(detected_names)

    # Create repo markers so environment_probe detects cursor and windsurf as well.
    (tmp_path / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    (tmp_path / ".windsurfrules").write_text("# existing windsurf rules\n", encoding="utf-8")
    (tmp_path / ".cursor").mkdir()

    env_probe = probe_environment(tmp_path, include_organ_activation=False)
    assert "cursor" in env_probe["detected_harnesses"]
    assert "windsurf" in env_probe["detected_harnesses"]

    first = export_harness_bridges(tmp_path, harnesses=list(SIX_HARNESSES))
    assert first["ok"] is True
    assert first["exit_code"] == 0

    for rel in EXPECTED_BRIDGE_FILES:
        path = tmp_path / rel
        assert path.is_file(), f"Missing bridge file: {rel}"
        text = path.read_text(encoding="utf-8")
        assert BRIDGE_START in text, f"Missing managed block marker in {rel}"

    # Verify user content in .windsurfrules survived merge.
    assert "# existing windsurf rules" in (tmp_path / ".windsurfrules").read_text(encoding="utf-8")

    # Idempotency / zero-drift check on second pass.
    check_res = export_harness_bridges(tmp_path, harnesses=list(SIX_HARNESSES), check=True)
    assert check_res["ok"] is True
    assert check_res["exit_code"] == 0
    assert check_res["drifted"] == []
    assert check_res["missing"] == []

    # Gap analyzer recognizes managed bridges as configured.
    gaps = analyze_primitive_gaps(tmp_path, env_probe=env_probe)
    bridge_gap = next(g for g in gaps if g["primitive"] == "cross_harness_bridges")
    assert bridge_gap["status"] == "configured"
