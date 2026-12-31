"""Tests ensuring MCP server does not advertise slash-menu prompts (#6023)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.mcp_server.resources_and_prompts import (
    PROMPT_DEFINITIONS,
    MCPPromptError,
    get_prompt,
)
from fractalpus.mcp_server.server import MCPServer
from fractalpus.prompts.vault import PromptVault

LEGACY_PROMPTS = (
    "fractalpus/ship-wave",
    "fractalpus/recover-intent",
    "fractalpus/audit-pr",
)


def test_initialize_omits_prompts_capability_but_keeps_tools_and_resources(
    tmp_path: Path,
) -> None:
    server = MCPServer(repo_root=tmp_path)
    resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    )
    assert resp is not None
    caps = resp["result"]["capabilities"]
    assert "prompts" not in caps
    assert "tools" in caps
    assert "resources" in caps


def test_prompts_list_returns_empty_even_with_prompt_vault_entry(
    tmp_path: Path,
) -> None:
    vault = PromptVault(repo_root=tmp_path)
    vault.save(
        "custom-check",
        "Run targeted verification.",
        scope="repo",
        summary="Custom check prompt",
    )

    server = MCPServer(repo_root=tmp_path)
    resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "prompts/list", "params": {}}
    )
    assert resp is not None
    assert resp["result"] == {"prompts": []}


def test_legacy_prompts_absent_and_rejected(tmp_path: Path) -> None:
    assert PROMPT_DEFINITIONS == ()
    names = {item.get("name") for item in PROMPT_DEFINITIONS}
    for legacy_name in LEGACY_PROMPTS:
        assert legacy_name not in names
        with pytest.raises(MCPPromptError):
            get_prompt(legacy_name, repo_root=tmp_path)


def test_tools_and_resources_including_prompt_uri_remain_functional(
    tmp_path: Path,
) -> None:
    vault = PromptVault(repo_root=tmp_path)
    vault.save(
        "review-note",
        "Verify diff scope and tests.",
        scope="repo",
        summary="Review note prompt",
    )

    server = MCPServer(repo_root=tmp_path)

    tools_resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}}
    )
    assert tools_resp is not None
    assert len(tools_resp["result"]["tools"]) > 0

    res_list_resp = server.handle_message(
        {"jsonrpc": "2.0", "id": 4, "method": "resources/list", "params": {}}
    )
    assert res_list_resp is not None
    uris = {item["uri"] for item in res_list_resp["result"]["resources"]}
    assert "fractalpus://status" in uris
    assert "prompt://review-note" in uris

    status_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "resources/read",
            "params": {"uri": "fractalpus://status"},
        }
    )
    assert status_resp is not None
    status_text = status_resp["result"]["contents"][0]["text"]
    status_payload = json.loads(status_text)
    assert "tool_count" in status_payload

    prompt_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "resources/read",
            "params": {"uri": "prompt://review-note"},
        }
    )
    assert prompt_resp is not None
    prompt_text = prompt_resp["result"]["contents"][0]["text"]
    assert "Verify diff scope and tests." in prompt_text
