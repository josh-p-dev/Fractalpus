"""Unmocked regression tests for ONB-TRUTH-2 (#9948) CLI ergonomics and cold-wheel start."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import start_cmd


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _make_cold_plugin_root(base: Path) -> Path:
    """Create a minimal wheel-style bundled plugin root directory."""
    plugin_root = base / "_plugin_root"
    (plugin_root / "hooks").mkdir(parents=True, exist_ok=True)
    (plugin_root / "scripts").mkdir(parents=True, exist_ok=True)
    (plugin_root / "fractalpus.config.json").write_text(
        json.dumps(
            {
                "models": {
                    "l0": "gemini-4-neon-high",
                    "l1": "gemini-helium-medium",
                    "l2": "gemini-helium-low",
                    "worker": "gemini-helium-low",
                }
            }
        ),
        encoding="utf-8",
    )
    (plugin_root / "fractalpus.config.schema.json").write_text("{}", encoding="utf-8")
    (plugin_root / "hooks.json").write_text(json.dumps({"hooks": {}}), encoding="utf-8")
    return plugin_root


def test_gear_positional_shorthand_via_gear_and_config_gear(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "gear-repo"
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"gear_state": {"default": "cruise", "min_gear": "eco", "max_gear": "overdrive"}}),
        encoding="utf-8",
    )

    rc_eco = cli_main(["gear", "eco", "--repo", str(repo), "--json"])
    assert rc_eco == 0
    eco_payload = json.loads(capsys.readouterr().out)
    assert eco_payload["to_gear"] == "eco"

    rc_high = cli_main(["config", "gear", "high", "--repo", str(repo), "--json"])
    assert rc_high == 0
    high_payload = json.loads(capsys.readouterr().out)
    assert high_payload["to_gear"] == "high"

    rc_set = cli_main(["gear", "set", "cruise", "--repo", str(repo), "--json"])
    assert rc_set == 0
    cruise_payload = json.loads(capsys.readouterr().out)
    assert cruise_payload["to_gear"] == "cruise"

    rc_show = cli_main(["gear", "show", "--repo", str(repo), "--json"])
    assert rc_show == 0
    show_payload = json.loads(capsys.readouterr().out)
    assert show_payload["gear"] == "cruise"


def test_bare_catalog_defaults_to_list(capsys: pytest.CaptureFixture[str]) -> None:
    rc_text = cli_main(["catalog"])
    assert rc_text == 0
    text_out = capsys.readouterr().out
    assert text_out.strip()

    rc_json = cli_main(["catalog", "--json"])
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert isinstance(payload["packs"], list)

    rc_explicit = cli_main(["catalog", "list", "--json"])
    assert rc_explicit == 0
    explicit_payload = json.loads(capsys.readouterr().out)
    assert explicit_payload["ok"] is True
    assert explicit_payload["count"] == payload["count"]


def test_onboard_auto_json_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "onboard-auto-repo"
    repo.mkdir(parents=True, exist_ok=True)

    rc = cli_main(["onboard", "--repo", str(repo), "--auto", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert isinstance(payload, dict)
    assert Path(payload["repo_root"]).resolve() == repo.resolve()


def test_bare_mcp_defaults_to_serve_and_preserves_subcommands(
    capsys: pytest.CaptureFixture[str],
) -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_repo_root())
    env["FRACTALPUS_NATIVE_FIRST"] = "0"
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "mcp"],
        input="",
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"

    rc_list = cli_main(["mcp", "list-tools", "--json"])
    assert rc_list == 0
    tools_payload = json.loads(capsys.readouterr().out)
    assert isinstance(tools_payload.get("tools"), list)
    assert tools_payload["tools"]


def test_start_resolves_bundled_plugin_root_in_cold_wheel_layout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plugin_root = _make_cold_plugin_root(tmp_path)
    repo = tmp_path / "cold-user-repo"
    repo.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("FRACTALPUS_ROOT", str(plugin_root))
    assert start_cmd._resolve_plugin_root().resolve() == plugin_root.resolve()

    rc_dry = cli_main(
        [
            "start",
            "--repo-root",
            str(repo),
            "--dry-run",
            "--non-interactive",
            "--skip-demo",
            "--json",
        ]
    )
    assert rc_dry == 0
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["ok"] is True
    assert Path(dry_payload["hooks"]["plugin_root"]).resolve() == plugin_root.resolve()
    assert not (repo / ".ops" / "fractalpus.json").exists()

    rc = cli_main(
        [
            "start",
            "--repo-root",
            str(repo),
            "--non-interactive",
            "--skip-demo",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert Path(payload["hooks"]["plugin_root"]).resolve() == plugin_root.resolve()
    assert (repo / ".ops" / "fractalpus.json").is_file()
