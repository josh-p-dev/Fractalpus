"""Tests for BH-7A (#9494) 1-command cross-OS auto-repair helpers."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from fractalpus.mcp_server.client_installer import repair_stale_mcp_configs
from fractalpus.upgrade_cells.cross_os_shim_cell import repair_broken_python_shims
from fractalpus.upgrade_cells.path_shadow_healer_cell import repair_shadowed_binaries

SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")


def test_repair_stale_mcp_configs_preserves_other_servers_and_is_idempotent(tmp_path: Path) -> None:
    cfg = tmp_path / "mcp.json"
    cfg.write_text(
        json.dumps(
            {
                "theme": "dark",
                "customSetting": {"enabled": True},
                "mcpServers": {
                    "other-server": {"command": "other-bin", "args": ["--flag"]},
                    "fractalpus": {"command": "old-stale-fractalpus", "args": ["mcp", "serve"]},
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    first = repair_stale_mcp_configs(
        client="cursor",
        config_path=cfg,
        profile="core8",
        native_binary="new-fractalpus-native",
    )
    assert first["ok"] is True
    assert first["repaired_count"] == 1
    assert first["unchanged_count"] == 0
    assert SHA384_HEX_RE.match(first["receipt_sha384"])

    updated = json.loads(cfg.read_text(encoding="utf-8"))
    assert updated["theme"] == "dark"
    assert updated["customSetting"] == {"enabled": True}
    assert updated["mcpServers"]["other-server"] == {"command": "other-bin", "args": ["--flag"]}
    assert updated["mcpServers"]["fractalpus"] == {
        "command": "new-fractalpus-native",
        "args": ["mcp", "serve", "--profile", "core8"],
    }

    # Backup created on first repair.
    assert first["results"][0]["backup_path"] is not None
    assert Path(first["results"][0]["backup_path"]).is_file()

    # Second run is a clean idempotent no-op with deterministic SHA-384 receipt.
    second = repair_stale_mcp_configs(
        client="cursor",
        config_path=cfg,
        profile="core8",
        native_binary="new-fractalpus-native",
    )
    third = repair_stale_mcp_configs(
        client="cursor",
        config_path=cfg,
        profile="core8",
        native_binary="new-fractalpus-native",
    )
    assert second["ok"] is True
    assert second["repaired_count"] == 0
    assert second["unchanged_count"] == 1
    assert second["results"][0]["changed"] is False
    assert second["results"][0]["backup_path"] is None
    assert SHA384_HEX_RE.match(second["receipt_sha384"])
    assert second["receipt_sha384"] == third["receipt_sha384"]


def test_repair_stale_mcp_configs_toml_preserves_other_tables(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        'model = "default"\n\n'
        "[mcp_servers.other]\n"
        'command = "other-cmd"\n'
        'args = ["serve"]\n\n'
        "[mcp_servers.fractalpus]\n"
        'command = "stale-bin"\n'
        'args = ["mcp", "serve"]\n',
        encoding="utf-8",
    )

    res = repair_stale_mcp_configs(
        client="codex",
        config_path=cfg,
        profile="core8",
        native_binary="fresh-native",
    )
    assert res["ok"] is True
    assert res["repaired_count"] == 1
    assert SHA384_HEX_RE.match(res["receipt_sha384"])
    text = cfg.read_text(encoding="utf-8")
    assert 'command = "other-cmd"' in text
    assert 'command = "fresh-native"' in text
    assert 'model = "default"' in text

    again = repair_stale_mcp_configs(
        client="codex",
        config_path=cfg,
        profile="core8",
        native_binary="fresh-native",
    )
    assert again["repaired_count"] == 0
    assert again["unchanged_count"] == 1


def test_repair_broken_python_shims_cross_os_and_hooks(tmp_path: Path) -> None:
    target_py = str(tmp_path / "bin" / "python3")

    # Windows .cmd wrapper pointing to stale interpreter
    win_shim = tmp_path / "fractalpus.cmd"
    win_shim.write_text('@echo off\r\n"stale-python.exe" -m fractalpus %*\r\n', encoding="utf-8")

    # POSIX shebang wrapper pointing to stale interpreter
    posix_shim = tmp_path / "fractalpus"
    posix_shim.write_text("#!/stale/python3\nprint('ok')\n", encoding="utf-8")

    # hooks.json with bare python command
    hooks_json = tmp_path / "hooks.json"
    hooks_json.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": ".*", "hooks": [{"type": "command", "command": "python hook.py"}]}
                    ]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    first = repair_broken_python_shims(
        shim_paths=[win_shim, posix_shim],
        target_python=target_py,
        hooks_json_paths=[hooks_json],
    )
    assert first["ok"] is True
    assert first["repaired_count"] == 3
    assert SHA384_HEX_RE.match(first["receipt_sha384"])

    assert target_py in win_shim.read_text(encoding="utf-8")
    assert posix_shim.read_text(encoding="utf-8").startswith(f"#!{target_py}\n")
    assert "print('ok')" in posix_shim.read_text(encoding="utf-8")
    hooks_data = json.loads(hooks_json.read_text(encoding="utf-8"))
    stamped_cmd = hooks_data["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert target_py in stamped_cmd

    # Second run is a clean idempotent no-op with deterministic SHA-384 receipt.
    second = repair_broken_python_shims(
        shim_paths=[win_shim, posix_shim],
        target_python=target_py,
        hooks_json_paths=[hooks_json],
    )
    third = repair_broken_python_shims(
        shim_paths=[win_shim, posix_shim],
        target_python=target_py,
        hooks_json_paths=[hooks_json],
    )
    assert second["ok"] is True
    assert second["repaired_count"] == 0
    assert second["unchanged_count"] == 3
    assert SHA384_HEX_RE.match(second["receipt_sha384"])
    assert second["receipt_sha384"] == third["receipt_sha384"]


def test_repair_shadowed_binaries_preserves_active_and_is_idempotent(tmp_path: Path) -> None:
    active_dir = tmp_path / "active"
    stale_dir = tmp_path / "stale"
    quarantine_dir = tmp_path / "quarantine"
    active_dir.mkdir()
    stale_dir.mkdir()

    active_bin = active_dir / "fractalpus"
    stale_bin = stale_dir / "fractalpus"
    active_bin.write_bytes(b"active-binary-v2")
    stale_bin.write_bytes(b"stale-binary-v1")

    path_env = os.pathsep.join([str(stale_dir), str(active_dir)])
    first = repair_shadowed_binaries(
        path_env=path_env,
        active_binary=active_bin,
        active_version="2.0.0",
        binary_names=("fractalpus",),
        quarantine_dir=quarantine_dir,
        probe_versions=False,
    )
    assert first["ok"] is True
    assert first["healed"] is True
    assert first["repaired_count"] == 1
    assert SHA384_HEX_RE.match(first["receipt_sha384"])
    assert active_bin.is_file()
    assert not stale_bin.exists()

    # Second run is a clean idempotent no-op with deterministic SHA-384 receipt.
    second = repair_shadowed_binaries(
        path_env=path_env,
        active_binary=active_bin,
        active_version="2.0.0",
        binary_names=("fractalpus",),
        quarantine_dir=quarantine_dir,
        probe_versions=False,
    )
    third = repair_shadowed_binaries(
        path_env=path_env,
        active_binary=active_bin,
        active_version="2.0.0",
        binary_names=("fractalpus",),
        quarantine_dir=quarantine_dir,
        probe_versions=False,
    )
    assert second["ok"] is True
    assert second["healed"] is False
    assert second["repaired_count"] == 0
    assert active_bin.is_file()
    assert SHA384_HEX_RE.match(second["receipt_sha384"])
    assert second["receipt_sha384"] == third["receipt_sha384"]
