"""Tests for CK-1: 9-client MCP auto-installer with Codex TOML merger and atomic backup."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import tomllib

from fractalpus.mcp_server.client_installer import (
    SERVER_NAME,
    SUPPORTED_CLIENTS,
    detect_client_paths,
    install_mcp_client,
)

EXPECTED_CLIENTS = {
    "claude-desktop",
    "cursor",
    "vscode",
    "windsurf",
    "zed",
    "antigravity",
    "claude-code",
    "codex",
    "gemini-cli",
}


def test_supported_clients_has_all_nine() -> None:
    assert len(SUPPORTED_CLIENTS) == 9
    assert set(SUPPORTED_CLIENTS) == EXPECTED_CLIENTS


@pytest.mark.parametrize("platform_name", ["win32", "darwin", "linux"])
def test_all_nine_clients_install_preserve_and_idempotent(
    tmp_path: Path, platform_name: str
) -> None:
    home = tmp_path / platform_name
    env = {"APPDATA": str(home / "AppData" / "Roaming"), "XDG_CONFIG_HOME": str(home / ".config")}
    detected = detect_client_paths(platform_name=platform_name, home=home, env=env)
    assert set(detected) == EXPECTED_CLIENTS

    for name, spec in detected.items():
        spec.config_path.parent.mkdir(parents=True, exist_ok=True)
        if spec.config_format == "toml":
            spec.config_path.write_text(
                "# User Codex config\n"
                'model = "gpt-5"\n'
                "\n"
                "[mcp_servers.other]\n"
                'command = "other-mcp"\n'
                'args = ["--flag"]\n',
                encoding="utf-8",
            )
        else:
            spec.config_path.write_text(
                json.dumps(
                    {
                        "theme": "dark",
                        spec.server_key: {"other": {"command": "other-mcp", "args": []}},
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        receipt = install_mcp_client(
            client=name,
            profile="core8",
            platform_name=platform_name,
            home=home,
            env=env,
        )
        assert receipt["ok"] is True
        item = receipt["results"][0]
        assert item["status"] == "updated"
        assert item["backup_path"] is not None
        assert Path(item["backup_path"]).exists()

        if spec.config_format == "toml":
            raw = spec.config_path.read_text(encoding="utf-8")
            assert "# User Codex config" in raw
            parsed = tomllib.loads(raw)
            assert parsed["model"] == "gpt-5"
            assert parsed["mcp_servers"]["other"]["command"] == "other-mcp"
            assert SERVER_NAME in parsed["mcp_servers"]
        else:
            parsed = json.loads(spec.config_path.read_text(encoding="utf-8"))
            assert parsed["theme"] == "dark"
            assert parsed[spec.server_key]["other"]["command"] == "other-mcp"
            assert SERVER_NAME in parsed[spec.server_key]

        second = install_mcp_client(
            client=name,
            profile="core8",
            platform_name=platform_name,
            home=home,
            env=env,
        )
        assert second["ok"] is True
        assert second["results"][0]["status"] == "unchanged"
        assert second["results"][0]["changed"] is False


def test_codex_toml_update_and_uninstall_preserve_comments_and_tables(tmp_path: Path) -> None:
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.parent.mkdir(parents=True)
    original = (
        "# Top comment\n"
        'approval_mode = "auto"\n'
        "\n"
        "[mcp_servers.alpha]\n"
        'command = "alpha-bin"\n'
        'args = ["serve"]\n'
        "\n"
        "[mcp_servers.fractalpus]\n"
        'command = "old-bin"\n'
        'args = ["old"]\n'
        "\n"
        "[profiles.dev]\n"
        'model = "o3"\n'
    )
    cfg.write_text(original, encoding="utf-8")

    receipt = install_mcp_client(
        client="codex",
        profile="full",
        config_path=cfg,
        platform_name="linux",
        home=tmp_path,
    )
    assert receipt["ok"] is True
    assert receipt["results"][0]["status"] == "updated"
    backup = Path(receipt["results"][0]["backup_path"])
    assert backup.read_text(encoding="utf-8") == original

    updated = cfg.read_text(encoding="utf-8")
    assert "# Top comment" in updated
    parsed = tomllib.loads(updated)
    assert parsed["approval_mode"] == "auto"
    assert parsed["mcp_servers"]["alpha"]["command"] == "alpha-bin"
    assert parsed["profiles"]["dev"]["model"] == "o3"
    assert parsed["mcp_servers"]["fractalpus"]["args"] == ["mcp", "serve", "--profile", "full"]

    removed = install_mcp_client(
        client="codex",
        uninstall=True,
        config_path=cfg,
        platform_name="linux",
        home=tmp_path,
    )
    assert removed["ok"] is True
    assert removed["results"][0]["status"] == "uninstalled"
    after = tomllib.loads(cfg.read_text(encoding="utf-8"))
    assert "fractalpus" not in after["mcp_servers"]
    assert after["mcp_servers"]["alpha"]["command"] == "alpha-bin"
    assert after["profiles"]["dev"]["model"] == "o3"


def test_dry_run_makes_zero_mutations(tmp_path: Path) -> None:
    cfg = tmp_path / ".claude.json"
    receipt = install_mcp_client(
        client="claude-code",
        dry_run=True,
        config_path=cfg,
        platform_name="linux",
        home=tmp_path,
    )
    assert receipt["ok"] is True
    assert receipt["results"][0]["status"] == "would_create"
    assert not cfg.exists()

    codex_cfg = tmp_path / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    initial = 'model = "gpt-5"\n'
    codex_cfg.write_text(initial, encoding="utf-8")
    receipt2 = install_mcp_client(
        client="codex",
        dry_run=True,
        config_path=codex_cfg,
        platform_name="linux",
        home=tmp_path,
    )
    assert receipt2["ok"] is True
    assert receipt2["results"][0]["status"] == "would_install"
    assert codex_cfg.read_text(encoding="utf-8") == initial
    assert list(codex_cfg.parent.glob("*.bak")) == []
