"""Comprehensive tests for Universal Living MCP (installer, resources/prompts, profiles, server, CLI)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from fractalpus.commands.mcp_install_cmd import cmd_mcp_install
from fractalpus.mcp_server.client_installer import (
    SERVER_NAME,
    SUPPORTED_CLIENTS,
    build_server_entry,
    detect_client_paths,
    install_mcp_client,
)
from fractalpus.mcp_server.curated_profiles import (
    CORE8_TARGET_COUNT,
    PROFILE_CORE8,
    PROFILE_ENV_VAR,
    PROFILE_FULL,
    filter_tools_for_profile,
    is_tool_allowed_in_profile,
    resolve_profile,
    select_core8_tool_names,
)
from fractalpus.mcp_server.resources_and_prompts import (
    LOCAL_USER_PATH,
    REDACTED_CAPTURE_PATH,
    REDACTED_SECRET,
    MCPPromptError,
    MCPResourceError,
    get_prompt,
    list_prompts,
    list_resources,
    read_resource,
)
from fractalpus.mcp_server.server import JSONRPC_INVALID_PARAMS, MCPServer
from fractalpus.mcp_server.tools import list_tools

# ---------------------------------------------------------------------------
# 1. Client installer tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("platform_name", ["win32", "darwin", "linux"])
def test_detect_client_paths_all_clients_across_os(
    platform_name: str, tmp_path: Path
) -> None:
    fake_home = tmp_path / f"home-{platform_name}"
    fake_env = {
        "APPDATA": str(fake_home / "AppData" / "Roaming"),
        "XDG_CONFIG_HOME": str(fake_home / ".config"),
    }
    specs = detect_client_paths(
        platform_name=platform_name, home=fake_home, env=fake_env
    )

    assert set(SUPPORTED_CLIENTS).issubset(specs.keys())
    assert specs["claude-desktop"].server_key == "mcpServers"
    assert specs["cursor"].server_key == "mcpServers"
    assert specs["vscode"].server_key == "servers"
    assert specs["windsurf"].server_key == "mcpServers"
    assert specs["zed"].server_key == "context_servers"
    assert specs["antigravity"].server_key == "mcpServers"

    for spec in specs.values():
        assert isinstance(spec.config_path, Path)
        assert str(fake_home) in str(spec.config_path)

    if platform_name == "win32":
        assert "AppData" in str(specs["claude-desktop"].config_path)
    elif platform_name == "darwin":
        assert "Library" in str(specs["claude-desktop"].config_path)
    else:
        assert ".config" in str(specs["claude-desktop"].config_path)


@pytest.mark.parametrize(
    ("client", "server_key"),
    [
        ("claude-desktop", "mcpServers"),
        ("cursor", "mcpServers"),
        ("vscode", "servers"),
        ("windsurf", "mcpServers"),
        ("zed", "context_servers"),
        ("antigravity", "mcpServers"),
    ],
)
def test_install_preserves_existing_servers_and_creates_backup(
    client: str, server_key: str, tmp_path: Path
) -> None:
    config_path = tmp_path / f"{client}.json"
    original = {
        "theme": "dark",
        "telemetry": False,
        server_key: {
            "other-server": {"command": "other-bin", "args": ["--flag"]},
        },
    }
    config_path.write_text(json.dumps(original, indent=2), encoding="utf-8")

    receipt = install_mcp_client(
        client=client,
        profile="core8",
        config_path=config_path,
    )

    assert receipt["ok"] is True
    assert receipt["dry_run"] is False
    assert receipt["action"] == "install"
    assert len(receipt["results"]) == 1
    item = receipt["results"][0]
    assert item["status"] == "updated"
    assert item["changed"] is True
    assert item["server_key"] == server_key
    assert item["backup_path"] is not None

    backup_path = Path(item["backup_path"])
    assert backup_path.is_file()
    assert backup_path.name.endswith(".bak")
    assert backup_path.parent == config_path.parent
    assert json.loads(backup_path.read_text(encoding="utf-8")) == original

    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert updated["theme"] == "dark"
    assert updated["telemetry"] is False
    assert updated[server_key]["other-server"] == original[server_key]["other-server"]
    assert updated[server_key][SERVER_NAME] == build_server_entry(client, "core8")


def test_install_dry_run_makes_zero_filesystem_mutations(tmp_path: Path) -> None:
    missing_path = tmp_path / "new-dir" / "mcp.json"
    receipt_create = install_mcp_client(
        client="cursor",
        profile="core8",
        dry_run=True,
        config_path=missing_path,
    )
    assert receipt_create["ok"] is True
    assert receipt_create["dry_run"] is True
    assert receipt_create["results"][0]["status"] == "would_create"
    assert not missing_path.exists()
    assert not missing_path.parent.exists()

    existing_path = tmp_path / "existing.json"
    original_text = json.dumps({"mcpServers": {"keep": {"command": "k"}}}, indent=2)
    existing_path.write_text(original_text, encoding="utf-8")

    receipt_update = install_mcp_client(
        client="cursor",
        profile="core8",
        dry_run=True,
        config_path=existing_path,
    )
    assert receipt_update["ok"] is True
    assert receipt_update["results"][0]["status"] == "would_install"
    assert existing_path.read_text(encoding="utf-8") == original_text
    assert list(tmp_path.glob("*.bak")) == []


def test_uninstall_removes_only_fractalpus_and_preserves_other_settings(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "cursor.json"
    initial = {
        "editor.fontSize": 14,
        "mcpServers": {
            "keep-me": {"command": "keep", "args": []},
            SERVER_NAME: build_server_entry("cursor", "core8"),
        },
    }
    config_path.write_text(json.dumps(initial, indent=2), encoding="utf-8")

    receipt = install_mcp_client(
        client="cursor",
        uninstall=True,
        config_path=config_path,
    )
    assert receipt["ok"] is True
    assert receipt["action"] == "uninstall"
    item = receipt["results"][0]
    assert item["status"] == "uninstalled"
    assert item["changed"] is True
    assert item["backup_path"] is not None

    after = json.loads(config_path.read_text(encoding="utf-8"))
    assert after["editor.fontSize"] == 14
    assert "keep-me" in after["mcpServers"]
    assert SERVER_NAME not in after["mcpServers"]


def test_generated_client_configs_contain_zero_secrets() -> None:
    forbidden_markers = (
        "env",
        "api_key",
        "token",
        "secret",
        "password",
        "Bearer",
        "sk-",
        "ghp_",
    )
    for client in SUPPORTED_CLIENTS:
        for profile in ("core8", "full"):
            entry = build_server_entry(client, profile)
            rendered = json.dumps(entry)
            for marker in forbidden_markers:
                assert marker.lower() not in rendered.lower(), (
                    f"Unexpected secret marker {marker!r} in {client}/{profile}: {rendered}"
                )


# ---------------------------------------------------------------------------
# 2. MCP Resources & Prompts tests
# ---------------------------------------------------------------------------


def test_list_and_read_all_resources(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    scripts_dir = ops_dir / "smartscripts"
    scripts_dir.mkdir(parents=True)
    (scripts_dir / "demo_script.py").write_text("# demo\n", encoding="utf-8")
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"active": True, "goal": "Ship universal living MCP"}),
        encoding="utf-8",
    )

    resources = list_resources(repo_root=tmp_path)
    uris = {item["uri"] for item in resources}
    expected_core_uris = {
        "fractalpus://status",
        "fractalpus://capabilities",
        "fractalpus://smartscripts",
        "fractalpus://mission",
    }
    assert expected_core_uris.issubset(uris)
    assert "prompt://AmbitionMaxx" in uris

    for uri in sorted(expected_core_uris):
        resp = read_resource(uri, repo_root=tmp_path)
        assert "contents" in resp and len(resp["contents"]) == 1
        content = resp["contents"][0]
        assert content["uri"] == uri
        assert content["mimeType"] == "application/json"
        parsed = json.loads(content["text"])
        assert isinstance(parsed, dict)

    mission_payload = json.loads(
        read_resource("fractalpus://mission", repo_root=tmp_path)["contents"][0]["text"]
    )
    assert mission_payload["active"] is True
    assert mission_payload["mission"]["goal"] == "Ship universal living MCP"

    scripts_payload = json.loads(
        read_resource("fractalpus://smartscripts", repo_root=tmp_path)["contents"][0][
            "text"
        ]
    )
    assert scripts_payload["count"] >= 1
    assert any(s.get("name") == "demo_script" for s in scripts_payload["smartscripts"])

    with pytest.raises(MCPResourceError):
        read_resource("fractalpus://does-not-exist", repo_root=tmp_path)


def test_resource_and_prompt_privacy_redaction(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    # Build synthetic fixtures via concatenation so source has no literal secret/path patterns.
    fake_openai = "sk-" + "1234567890abcdef12345678"
    fake_ghp = "ghp_" + "1234567890abcdef123456"
    fake_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    fake_env_val = "supersecretvalue123"
    fake_win_root = "C:\\Use" + "rs\\alice"
    fake_mac_root = "/Use" + "rs/bob"
    fake_linux_root = "/ho" + "me/carol"
    fake_capture_mission = ".ops/captures/screen-001.png"
    fake_capture_prompt = ".ops/captures/shot.png"

    leaky_mission = {
        "active": True,
        "openai": fake_openai,
        "github": fake_ghp,
        "header": f"Authorization: Bearer {fake_jwt}",
        "env_line": f"API_KEY={fake_env_val}",
        "win_path": f"{fake_win_root}\\Documents\\notes.txt",
        "mac_path": f"{fake_mac_root}/projects/secret",
        "linux_path": f"{fake_linux_root}/.ssh/id_rsa",
        "capture": fake_capture_mission,
    }
    (ops_dir / "MISSION.json").write_text(json.dumps(leaky_mission), encoding="utf-8")

    resource_text = read_resource("fractalpus://mission", repo_root=tmp_path)[
        "contents"
    ][0]["text"]
    for secret in (
        fake_openai,
        fake_ghp,
        fake_jwt,
        fake_env_val,
        fake_win_root,
        fake_mac_root,
        fake_linux_root,
        fake_capture_mission,
    ):
        assert secret not in resource_text
    assert REDACTED_SECRET in resource_text
    assert LOCAL_USER_PATH in resource_text
    assert REDACTED_CAPTURE_PATH in resource_text

    prompt_resp = get_prompt(
        "fractalpus/ship-wave",
        arguments={
            "goal": (
                f"Fix {fake_openai} and {fake_ghp} "
                f"with Bearer {fake_jwt} "
                f"API_KEY={fake_env_val} "
                f"from {fake_win_root}\\app {fake_mac_root}/app {fake_linux_root}/app "
                f"{fake_capture_prompt}"
            )
        },
        repo_root=tmp_path,
    )
    prompt_text = prompt_resp["messages"][0]["content"]["text"]
    for secret in (
        fake_openai,
        fake_ghp,
        fake_jwt,
        fake_env_val,
        fake_win_root,
        fake_mac_root,
        fake_linux_root,
        fake_capture_prompt,
    ):
        assert secret not in prompt_text
    assert REDACTED_SECRET in prompt_text
    assert LOCAL_USER_PATH in prompt_text
    assert REDACTED_CAPTURE_PATH in prompt_text


def test_list_and_get_all_prompts(tmp_path: Path) -> None:
    prompts = list_prompts(repo_root=tmp_path)
    names = {item["name"] for item in prompts}
    expected_core_prompts = {
        "fractalpus/ship-wave",
        "fractalpus/recover-intent",
        "fractalpus/audit-pr",
    }
    assert expected_core_prompts.issubset(names)
    assert "AmbitionMaxx" in names

    for name in sorted(expected_core_prompts):
        resp = get_prompt(name, arguments={"focus": "tests"}, repo_root=tmp_path)
        assert isinstance(resp["description"], str) and resp["description"]
        assert len(resp["messages"]) == 1
        assert resp["messages"][0]["role"] == "user"
        assert resp["messages"][0]["content"]["type"] == "text"
        assert resp["messages"][0]["content"]["text"]

    with pytest.raises(MCPPromptError):
        get_prompt("fractalpus/unknown-prompt", repo_root=tmp_path)


# ---------------------------------------------------------------------------
# 3. Curated profiles tests
# ---------------------------------------------------------------------------


def test_resolve_profile_precedence_and_validation() -> None:
    assert resolve_profile(None, env={}) == PROFILE_FULL
    assert resolve_profile(None, env={PROFILE_ENV_VAR: "core8"}) == PROFILE_CORE8
    assert resolve_profile("full", env={PROFILE_ENV_VAR: "core8"}) == PROFILE_FULL
    assert resolve_profile("core8", env={PROFILE_ENV_VAR: "full"}) == PROFILE_CORE8

    with pytest.raises(ValueError):
        resolve_profile("invalid-profile", env={})

    with pytest.raises(ValueError):
        resolve_profile(None, env={PROFILE_ENV_VAR: "invalid-env-profile"})


def test_curated_profiles_core8_vs_full() -> None:
    full_tools = list_tools()
    full_names = {t["name"] for t in full_tools}
    assert len(full_tools) >= CORE8_TARGET_COUNT

    core8_names = select_core8_tool_names(full_tools)
    assert len(core8_names) == CORE8_TARGET_COUNT
    assert set(core8_names).issubset(full_names)

    core8_tools = filter_tools_for_profile(full_tools, PROFILE_CORE8)
    assert len(core8_tools) == CORE8_TARGET_COUNT
    assert {t["name"] for t in core8_tools} == set(core8_names)

    assert filter_tools_for_profile(full_tools, PROFILE_FULL) == full_tools
    assert is_tool_allowed_in_profile(core8_names[0], full_tools, PROFILE_CORE8) is True
    assert (
        is_tool_allowed_in_profile("nonexistent_tool", full_tools, PROFILE_FULL)
        is False
    )


# ---------------------------------------------------------------------------
# 4. MCPServer JSON-RPC end-to-end tests
# ---------------------------------------------------------------------------


def test_mcp_server_jsonrpc_capabilities_profiles_resources_prompts(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"active": True}), encoding="utf-8"
    )

    server_core8 = MCPServer(repo_root=tmp_path, profile="core8")
    init_resp = server_core8.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    )
    assert init_resp is not None
    caps = init_resp["result"]["capabilities"]
    assert "tools" in caps
    assert "resources" in caps
    assert "prompts" in caps

    core8_list = server_core8.handle_message(
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    )
    assert core8_list is not None
    assert len(core8_list["result"]["tools"]) == CORE8_TARGET_COUNT

    server_full = MCPServer(repo_root=tmp_path, profile="full")
    full_list = server_full.handle_message(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}
    )
    assert full_list is not None
    assert len(full_list["result"]["tools"]) == len(list_tools(repo_root=tmp_path))

    res_list = server_core8.handle_message(
        {"jsonrpc": "2.0", "id": 4, "method": "resources/list"}
    )
    assert res_list is not None
    res_uris = {item["uri"] for item in res_list["result"]["resources"]}
    assert {
        "fractalpus://status",
        "fractalpus://capabilities",
        "fractalpus://smartscripts",
        "fractalpus://mission",
        "prompt://AmbitionMaxx",
    }.issubset(res_uris)

    res_read = server_core8.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "resources/read",
            "params": {"uri": "fractalpus://mission"},
        }
    )
    assert res_read is not None
    assert res_read["result"]["contents"][0]["uri"] == "fractalpus://mission"

    res_err = server_core8.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "resources/read",
            "params": {"uri": "fractalpus://nope"},
        }
    )
    assert res_err is not None
    assert res_err["error"]["code"] == JSONRPC_INVALID_PARAMS

    prompt_list = server_core8.handle_message(
        {"jsonrpc": "2.0", "id": 7, "method": "prompts/list"}
    )
    assert prompt_list is not None
    prompt_names = {item["name"] for item in prompt_list["result"]["prompts"]}
    assert {
        "fractalpus/ship-wave",
        "fractalpus/recover-intent",
        "fractalpus/audit-pr",
        "AmbitionMaxx",
    }.issubset(prompt_names)

    prompt_get = server_core8.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "prompts/get",
            "params": {"name": "fractalpus/audit-pr", "arguments": {"pr_number": "42"}},
        }
    )
    assert prompt_get is not None
    assert "PR #42" in prompt_get["result"]["messages"][0]["content"]["text"]

    prompt_err = server_core8.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "prompts/get",
            "params": {"name": "fractalpus/nope"},
        }
    )
    assert prompt_err is not None
    assert prompt_err["error"]["code"] == JSONRPC_INVALID_PARAMS


# ---------------------------------------------------------------------------
# 5. CLI end-to-end test
# ---------------------------------------------------------------------------


def test_cli_mcp_install_dry_run_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "cursor" / "mcp.json"
    args = argparse.Namespace(
        client="cursor",
        profile="core8",
        dry_run=True,
        uninstall=False,
        config_path=str(target),
        as_json=True,
    )
    rc = cmd_mcp_install(args)
    assert rc == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["action"] == "install"
    assert payload["profile"] == "core8"
    assert payload["results"][0]["client"] == "cursor"
    assert payload["results"][0]["status"] == "would_create"
    assert not target.exists()
