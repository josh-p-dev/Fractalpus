"""Behavioral tests for live MCP registration, version sync, and effective receipts."""

from __future__ import annotations

from pathlib import Path

import pytest

from fractalpus.mcp_server.live_state import (
    read_mcp_server_live,
    record_mcp_tool_invocation,
    register_mcp_server_live,
    stamp_upgrade_epoch,
)


def test_register_mcp_server_live_derives_tools_version_and_epoch(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "9.8.7"\n',
        encoding="utf-8",
    )
    epoch = stamp_upgrade_epoch(tmp_path, version="9.8.7", commit_sha="abc123")
    tools = [
        {"name": "beta_tool"},
        {"name": "alpha_tool"},
        {"name": "beta_tool"},
        "gamma_tool",
        {"name": "   "},
    ]

    state = register_mcp_server_live(tmp_path, tools=tools)
    persisted = read_mcp_server_live(tmp_path)

    assert persisted is not None
    assert state == persisted
    assert persisted["version"] == "9.8.7"
    assert persisted["tools"] == ["alpha_tool", "beta_tool", "gamma_tool"]
    assert persisted["tool_count"] == 3
    assert persisted["observed_upgrade_epoch"] == epoch["upgrade_epoch"]
    assert persisted["reload_required"] is False
    assert persisted["generation_state"] == "active"
    assert persisted["effective_invocations"] == 0


def test_record_mcp_tool_invocation_increments_and_emits_effective_receipt(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "9.8.7"\n',
        encoding="utf-8",
    )
    stamp_upgrade_epoch(tmp_path, version="9.8.7", commit_sha="abc123")
    register_mcp_server_live(tmp_path, tools=["fractalpus_status", "octopus_brain"])

    first = record_mcp_tool_invocation(tmp_path, tool_name="fractalpus_status")
    assert first["effective_invocations"] == 1
    assert first["last_effective_receipt"]["receipt_key"] == "mcp:fractalpus_status"
    assert first["last_effective_receipt"]["tool_name"] == "fractalpus_status"
    assert first["last_effective_receipt"]["status"] == "effective"
    assert first["last_effective_receipt"]["invocation_seq"] == 1
    assert first["last_effective_receipt"]["timestamp_utc"].endswith("Z")

    second = record_mcp_tool_invocation(tmp_path, tool_name="fractalpus_status")
    persisted = read_mcp_server_live(tmp_path)
    assert persisted is not None
    assert second["effective_invocations"] == 2
    assert persisted["effective_invocations"] == 2
    entry = persisted["effective_receipts"]["mcp:fractalpus_status"]
    assert entry["count"] == 2
    assert entry["status"] == "effective"
    assert entry["tool_name"] == "fractalpus_status"
    assert entry["last_timestamp_utc"].endswith("Z")


def test_stale_epoch_sets_reload_required_true(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "fractalpus"\nversion = "1.2.3"\n',
        encoding="utf-8",
    )
    first_epoch = stamp_upgrade_epoch(tmp_path, version="1.2.3", commit_sha="sha-1")
    register_mcp_server_live(
        tmp_path,
        tools=["tool_a", "tool_b"],
        observed_upgrade_epoch=first_epoch["upgrade_epoch"],
    )
    assert read_mcp_server_live(tmp_path)["reload_required"] is False

    # Advance .ops/upgrade_epoch.json past the server's observed epoch.
    stamp_upgrade_epoch(tmp_path, version="1.2.4", commit_sha="sha-2")

    updated = record_mcp_tool_invocation(tmp_path, tool_name="tool_a")
    assert updated["reload_required"] is True

    stale_reg = register_mcp_server_live(
        tmp_path,
        tools=["tool_a", "tool_b"],
        observed_upgrade_epoch=first_epoch["upgrade_epoch"],
    )
    assert stale_reg["reload_required"] is True
    assert stale_reg["generation_state"] == "pending"


def test_dynamic_tool_count_is_never_hardcoded(tmp_path: Path) -> None:
    three_tools = [f"tool_{i}" for i in range(3)]
    twelve_tools = {f"tool_{i}": object() for i in range(12)}

    state_3 = register_mcp_server_live(tmp_path, tools=three_tools, version="1.0.0")
    assert state_3["tool_count"] == len(three_tools)
    assert state_3["tools"] == sorted(three_tools)

    state_12 = register_mcp_server_live(tmp_path, tools=twelve_tools, version="1.0.0")
    assert state_12["tool_count"] == len(twelve_tools)
    assert state_12["tools"] == sorted(twelve_tools)
    assert state_12["tool_count"] > state_3["tool_count"]


def test_record_invocation_rejects_empty_tool_name(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="tool_name"):
        record_mcp_tool_invocation(tmp_path, tool_name="   ")
