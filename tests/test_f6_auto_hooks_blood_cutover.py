"""Tests for F6-2 (#7144): auto direct-Blood hooks.json cutover on install/upgrade."""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._install_helpers import stamp_hooks_manifests_in_root
from fractalpus.native_cutover.hooks_rewriter import (
    NATIVE_HOOK_SECTIONS,
    detect_hooks_mode,
    format_native_hook_command,
    maybe_auto_cutover_hooks_json,
)


def _sample_hooks_config() -> dict[str, Any]:
    return {
        "fractalpus-pre-tool-use": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "python ./hooks/pre_tool_use_dispatcher.py",
                        }
                    ],
                }
            ]
        },
        "fractalpus-pre-invocation": {
            "PreInvocation": [
                {
                    "type": "command",
                    "command": "python ./hooks/pre_invocation_dispatcher.py",
                }
            ]
        },
        "fractalpus-post-tool-use": {
            "PostToolUse": [
                {
                    "type": "command",
                    "command": "python ./hooks/post_tool_use_dispatcher.py",
                }
            ]
        },
        "fractalpus-session-mission": {
            "SessionStart": [
                {
                    "type": "command",
                    "command": "python ./hooks/session_start.py",
                }
            ]
        },
        "fractalpus-session-end-octopus": {
            "Stop": [
                {
                    "type": "command",
                    "command": "python ./hooks/session_end_octopus_hook.py",
                }
            ]
        },
        "user-custom-hook": {
            "PostToolUse": [
                {
                    "type": "command",
                    "command": "echo keep-me",
                }
            ]
        },
    }


def _make_fake_native_binary(directory: Path, name: str, version: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        path = directory / f"{name}.cmd" if not name.endswith((".exe", ".cmd", ".bat")) else directory / name
        path.write_text(f"@echo off\r\necho fractalpus-native {version}\r\n", encoding="utf-8")
        return path
    path = directory / name
    path.write_text(f"#!/bin/sh\necho 'fractalpus-native {version}'\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_format_native_hook_command_unified_and_windowless(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    native_exe = bin_dir / "fractalpus-native.exe"
    nativew_exe = bin_dir / "fractalpus-nativew.exe"
    native_exe.write_bytes(b"")
    nativew_exe.write_bytes(b"")

    cmd_win = format_native_hook_command(native_exe, "pre-tool-use", platform="win32")
    assert cmd_win.endswith(" hooks pre-tool-use")
    assert "fractalpus-nativew.exe" in cmd_win

    cmd_posix = format_native_hook_command(native_exe, "stop", platform="linux")
    assert cmd_posix.endswith(" hooks stop")
    assert "fractalpus-native.exe" in cmd_posix


def test_auto_cutover_when_version_matches_and_idempotent(
    tmp_path: Path, monkeypatch: Any
) -> None:
    hooks_path = tmp_path / "hooks.json"
    hooks_path.write_text(json.dumps(_sample_hooks_config(), indent=2), encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        fake_exe = bin_dir / "fractalpus-native.exe"
        fake_exe.write_bytes(b"")
        import subprocess as _sp

        monkeypatch.setattr(
            _sp,
            "run",
            lambda *args, **kwargs: _sp.CompletedProcess(
                args=args[0], returncode=0, stdout="fractalpus-native 5.21.34\n", stderr=""
            ),
        )
    else:
        fake_exe = _make_fake_native_binary(bin_dir, "fractalpus-native", "5.21.34")

    res = maybe_auto_cutover_hooks_json(
        hooks_path,
        expected_version="5.21.34",
        native_hooks_exe=fake_exe,
        python_exe=sys.executable,
    )
    assert res.ok is True
    assert res.mode == "native_direct"
    assert res.commands_rewritten == len(NATIVE_HOOK_SECTIONS)

    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    # Unrelated custom hook preserved verbatim.
    assert data["user-custom-hook"]["PostToolUse"][0]["command"] == "echo keep-me"

    detected = detect_hooks_mode(hooks_path)
    assert detected["mode"] == "native_direct"
    assert detected["python_command_count"] == 0
    assert detected["native_command_count"] == len(NATIVE_HOOK_SECTIONS)

    # Idempotency on second run.
    res2 = maybe_auto_cutover_hooks_json(
        hooks_path,
        expected_version="5.21.34",
        native_hooks_exe=fake_exe,
        python_exe=sys.executable,
    )
    assert res2.ok is True
    assert res2.mode == "native_direct"
    assert res2.commands_rewritten == 0
    assert res2.reason == "already_native_direct"


def test_auto_cutover_falls_back_when_binary_missing(tmp_path: Path) -> None:
    hooks_path = tmp_path / "hooks.json"
    hooks_path.write_text(json.dumps(_sample_hooks_config(), indent=2), encoding="utf-8")

    missing_exe = tmp_path / "does-not-exist" / "fractalpus-native.exe"
    res = maybe_auto_cutover_hooks_json(
        hooks_path,
        expected_version="5.21.34",
        native_hooks_exe=missing_exe,
        python_exe=sys.executable,
    )
    assert res.ok is True
    assert res.mode == "python_stamp"
    detected = detect_hooks_mode(hooks_path)
    assert detected["mode"] == "python_fallback"


def test_auto_cutover_falls_back_when_version_mismatches(tmp_path: Path) -> None:
    hooks_path = tmp_path / "hooks.json"
    hooks_path.write_text(json.dumps(_sample_hooks_config(), indent=2), encoding="utf-8")

    stale_exe = _make_fake_native_binary(tmp_path / "bin", "fractalpus-native", "5.20.0")
    res = maybe_auto_cutover_hooks_json(
        hooks_path,
        expected_version="5.21.34",
        native_hooks_exe=stale_exe,
        python_exe=sys.executable,
    )
    assert res.ok is True
    assert res.mode == "python_stamp"
    detected = detect_hooks_mode(hooks_path)
    assert detected["mode"] == "python_fallback"


def test_stamp_hooks_manifests_in_root_records_cutover_and_succeeds(tmp_path: Path) -> None:
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    (plugin_root / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.21.34"}), encoding="utf-8"
    )
    (plugin_root / "hooks.json").write_text(
        json.dumps(_sample_hooks_config(), indent=2), encoding="utf-8"
    )

    summary = stamp_hooks_manifests_in_root(
        plugin_root,
        python_exe=sys.executable,
        require_antigravity_hooks=True,
    )
    assert summary["ok"] is True
    ag_res = summary["manifests"]["antigravity"]
    assert ag_res["ok"] is True
    assert "native_cutover" in ag_res
    assert ag_res["native_cutover"]["ok"] is True
