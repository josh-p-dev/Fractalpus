"""Tests for the native MCP server cutover (#7093)."""

from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest

from fractalpus.mcp_server.client_installer import (
    NATIVE_BINARY_BASENAME,
    SERVER_NAME,
    SUPPORTED_CLIENTS,
    build_server_entry,
    install_mcp_client,
    native_binary_name,
    resolve_mcp_server_command,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

PLATFORMS = ("win32", "linux", "darwin")


@pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
@pytest.mark.parametrize("platform_name", PLATFORMS)
def test_build_server_entry_defaults_to_native_binary(
    client: str, platform_name: str
) -> None:
    expected_cmd = (
        f"{NATIVE_BINARY_BASENAME}.exe"
        if platform_name == "win32"
        else NATIVE_BINARY_BASENAME
    )
    assert native_binary_name(platform_name=platform_name) == expected_cmd
    entry = build_server_entry(client, profile="full", platform_name=platform_name)

    if client == "zed":
        assert entry == {
            "command": {
                "path": expected_cmd,
                "args": ["mcp", "serve", "--profile", "full"],
            }
        }
    elif client == "vscode":
        assert entry == {
            "type": "stdio",
            "command": expected_cmd,
            "args": ["mcp", "serve", "--profile", "full"],
        }
    else:
        assert entry == {
            "command": expected_cmd,
            "args": ["mcp", "serve", "--profile", "full"],
        }

    # Secret-free guarantee: never inject env/token keys into client config.
    assert "env" not in entry
    assert "apiKey" not in entry


@pytest.mark.parametrize("client", SUPPORTED_CLIENTS)
def test_build_server_entry_python_fallback(client: str) -> None:
    entry = build_server_entry(client, profile="core8", prefer_native=False)
    if client == "zed":
        assert entry["command"]["path"] == SERVER_NAME
    else:
        assert entry["command"] == SERVER_NAME


def test_resolve_mcp_server_command_custom_binary() -> None:
    assert (
        resolve_mcp_server_command(
            prefer_native=True, native_binary="/opt/bin/custom-fractalpus-native"
        )
        == "/opt/bin/custom-fractalpus-native"
    )
    assert (
        resolve_mcp_server_command(
            prefer_native=False, native_binary="/opt/bin/custom-fractalpus-native"
        )
        == SERVER_NAME
    )


def test_install_mcp_client_dry_run_forwards_native_options(tmp_path: Path) -> None:
    cfg = tmp_path / "mcp_config.json"
    receipt = install_mcp_client(
        client="cursor",
        profile="full",
        dry_run=True,
        config_path=cfg,
        platform_name="linux",
        home=tmp_path,
        prefer_native=True,
        native_binary="fractalpus-native-custom",
    )
    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert len(receipt["results"]) == 1
    assert receipt["results"][0]["entry"] == {
        "command": "fractalpus-native-custom",
        "args": ["mcp", "serve", "--profile", "full"],
    }
    assert not cfg.exists()


def test_native_mcp_server_live_startup_benchmark() -> None:
    binary = shutil.which(NATIVE_BINARY_BASENAME) or shutil.which(
        f"{NATIVE_BINARY_BASENAME}.exe"
    )
    if not binary:
        pytest.skip("fractalpus-native binary not available on PATH")

    t0 = time.perf_counter()
    proc = subprocess.run(
        [binary, "--version"],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
        **windows_silent_subprocess_kwargs(),
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0
    assert elapsed_ms < 5000.0
