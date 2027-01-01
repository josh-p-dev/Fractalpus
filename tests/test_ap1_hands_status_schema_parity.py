"""Schema-parity and behavioral tests for AP-1 (#8038): ``hands status``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus import cli_fastpath
from fractalpus.commands import hands_cmd


def _status_args(repo: Path, *, as_json: bool) -> argparse.Namespace:
    return argparse.Namespace(
        hands_command="status",
        repo=str(repo),
        host="127.0.0.1",
        port=1,
        no_cache=True,
        no_cdp_probe=True,
        json=as_json,
    )


def test_real_core_bootstrap_piped_through_cmd_hands_status(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    exe_name = "ghost-hands-cli.exe" if sys.platform == "win32" else "ghost-hands-cli"
    fake_cli = tmp_path / exe_name
    fake_cli.write_bytes(b"fake-cli")
    fake_cli.chmod(0o755)
    monkeypatch.setenv("FRACTALPUS_GHOST_HANDS_CLI_BIN", str(fake_cli))

    ab = cli_fastpath._load_hands_bootstrap()
    assert ab is not None
    monkeypatch.setattr(hands_cmd, "_load_autonomic_bootstrap", lambda: ab)

    # JSON output
    rc_json = hands_cmd.cmd_hands(_status_args(tmp_path, as_json=True))
    out_json = capsys.readouterr().out
    assert rc_json == 0
    payload = json.loads(out_json)

    expected_cli_path = hands_cmd._default_mask_home_path(str(fake_cli))
    assert payload["platform"] == sys.platform
    assert payload["desktop"]["platform"] == sys.platform
    assert payload["desktop"]["ghost_hands_cli_available"] is True
    assert expected_cli_path in payload["desktop"]["ghost_hands_cli_path"]
    assert payload["desktop"]["ghost_handsd_available"] is False
    assert payload["desktop"]["daemon_available"] is False
    assert isinstance(payload["probe_ms"], (int, float))
    assert payload["probe_ms"] > 0.0

    # Human output
    rc_human = hands_cmd.cmd_hands(_status_args(tmp_path, as_json=False))
    out_human = capsys.readouterr().out
    assert rc_human == 0
    assert f"platform           : {sys.platform}" in out_human
    assert "ghost-hands-cli    : True (" in out_human
    assert expected_cli_path in out_human
    assert "ghost-handsd       : False" in out_human
    assert "unknown" not in out_human.split("ghost-handsd")[1].splitlines()[0]
    assert "probe_ms=" in out_human


def test_format_hands_human_status_schema_parity_legacy_vs_v2() -> None:
    legacy_payload: dict[str, Any] = {
        "ok": True,
        "desktop": {
            "platform": sys.platform,
            "gh_cli_available": True,
            "gh_cli_path": "/opt/bin/ghost-hands-cli",
            "gh_daemon_available": False,
        },
        "browser": {
            "binary_path": "/opt/bin/chrome",
            "binary_name": "chrome",
            "cdp_live": False,
        },
    }
    v2_payload: dict[str, Any] = {
        "ok": True,
        "desktop": {
            "platform": sys.platform,
            "native_cli_available": True,
            "native_cli_path": "/opt/bin/ghost-hands-cli",
            "daemon_available": False,
        },
        "browser": {
            "binary_path": "/opt/bin/chrome",
            "binary_name": "chrome",
            "cdp_live": False,
        },
    }

    legacy_text = hands_cmd._format_hands_human("status", legacy_payload)
    v2_text = hands_cmd._format_hands_human("status", v2_payload)
    assert legacy_text == v2_text
    assert f"platform           : {sys.platform}" in v2_text
    assert "ghost-hands-cli    : True (/opt/bin/ghost-hands-cli)" in v2_text
    assert "ghost-handsd       : False" in v2_text
    assert "binary             : /opt/bin/chrome" in v2_text


def test_browser_discovery_on_path_and_when_absent(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    class _MinimalBootstrap:
        def probe_ghost_hands_readiness(self, **kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "desktop": {}, "browser": {}}

    monkeypatch.setattr(hands_cmd, "_load_autonomic_bootstrap", lambda: _MinimalBootstrap())
    monkeypatch.setenv("FRACTALPUS_DISABLE_STANDARD_BROWSER_PATHS", "1")

    # Present on PATH
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    browser_name = "chrome.exe" if sys.platform == "win32" else "chrome"
    fake_browser = bin_dir / browser_name
    fake_browser.write_bytes(b"fake-browser")
    fake_browser.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))

    expected_browser_path = hands_cmd._default_mask_home_path(str(fake_browser))
    assert hands_cmd.cmd_hands(_status_args(tmp_path, as_json=True)) == 0
    found_payload = json.loads(capsys.readouterr().out)
    assert found_payload["browser"]["binary_path"].lower() == expected_browser_path.lower()
    assert found_payload["browser"]["binary_name"].lower() == browser_name.lower()
    assert found_payload["browser"]["browser_available"] is True

    assert hands_cmd.cmd_hands(_status_args(tmp_path, as_json=False)) == 0
    found_human = capsys.readouterr().out
    assert expected_browser_path.lower() in found_human.lower()

    # Genuinely absent
    monkeypatch.setenv("PATH", "")
    assert hands_cmd.cmd_hands(_status_args(tmp_path, as_json=False)) == 0
    absent_human = capsys.readouterr().out
    assert "binary             : none" in absent_human


def test_bucket_a_home_path_masking_with_and_without_bootstrap_helper(
    monkeypatch, capsys, tmp_path: Path
) -> None:
    home_child = str(Path.home() / "synthetic_gh_dir" / "ghost-hands-cli")

    class _BootstrapWithoutMask:
        mask_home_path = None

        def probe_ghost_hands_readiness(self, **kwargs: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "desktop": {
                    "platform": sys.platform,
                    "ghost_hands_cli_available": True,
                    "ghost_hands_cli_path": home_child,
                    "daemon_available": False,
                },
                "browser": {"binary_path": home_child},
            }

    class _BootstrapWithMask(_BootstrapWithoutMask):
        @staticmethod
        def mask_home_path(value: str) -> str:
            return hands_cmd._default_mask_home_path(value)

    for cls in (_BootstrapWithMask, _BootstrapWithoutMask):
        monkeypatch.setattr(hands_cmd, "_load_autonomic_bootstrap", lambda c=cls: c())

        assert hands_cmd.cmd_hands(_status_args(tmp_path, as_json=True)) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["desktop"]["ghost_hands_cli_path"].startswith("~")
        assert str(Path.home()) not in payload["desktop"]["ghost_hands_cli_path"]
        assert payload["browser"]["binary_path"].startswith("~")
        assert str(Path.home()) not in payload["browser"]["binary_path"]

        assert hands_cmd.cmd_hands(_status_args(tmp_path, as_json=False)) == 0
        human = capsys.readouterr().out
        assert "~" in human
        assert str(Path.home()) not in human
