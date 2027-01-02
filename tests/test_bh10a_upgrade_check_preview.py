"""Tests for BH-10A (#9531): `fractalpus upgrade --check` plain-English diff & changelog preview."""

from __future__ import annotations

import argparse
import json
import subprocess
import urllib.error
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import upgrade_cmd
from fractalpus.commands.cli_cells import _upgrade_helpers, upgrade_cell


def _make_check_args(
    *,
    as_json: bool = False,
    plugins_dir: Path | None = None,
    repo: Path | None = None,
    latest: bool = False,
    from_github: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        check=True,
        json=as_json,
        local_main=False,
        heal=False,
        home_dir=None,
        plugins_dir=str(plugins_dir) if plugins_dir is not None else None,
        repo=str(repo) if repo is not None else None,
        repo_root=None,
        latest=latest,
        from_github=from_github,
        auto_upgrade=False,
        verify_live_release=True,
        dry_run=False,
        mode=None,
        all_repos=False,
        migrate_legacy=False,
        force=False,
        ref="main",
        exact_tag=False,
        allow_downgrade=False,
        skip_gh_binaries=False,
        skip_native_binaries=False,
        skip_wheel=False,
        skip_native=False,
        rebuild_native=False,
        yes=False,
        non_interactive=False,
        no_consent=False,
        no_smartscripts=False,
    )


def _patch_cell_deps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    installed_version: str,
    release: dict[str, Any] | None = None,
    fetch_error: Exception | None = None,
    auto_hook: bool = False,
    plugin_root: Path | None = None,
) -> None:
    def _fake_fetch() -> dict[str, Any]:
        if fetch_error is not None:
            raise fetch_error
        return release if release is not None else {}

    def _fake_cli_attr(name: str, default: Any = None) -> Any:
        mapping: dict[str, Any] = {
            "find_plugin_root": lambda: plugin_root or Path("."),
            "get_plugin_version": lambda _root=None: installed_version,
            "_fetch_latest_github_release": _fake_fetch,
            "_is_auto_upgrade_hook_enabled": lambda: auto_hook,
            "_refresh_plugin_install": lambda **_kw: (_ for _ in ()).throw(
                AssertionError("_refresh_plugin_install must not be called for --check")
            ),
            "_cmd_upgrade_from_github": lambda *_a, **_kw: (_ for _ in ()).throw(
                AssertionError("_cmd_upgrade_from_github must not be called for --check")
            ),
        }
        return mapping.get(name, default)

    monkeypatch.setattr(upgrade_cell, "_cli_attr", _fake_cli_attr)


def test_up_to_date_text_and_json_parity(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    release = {
        "tag_name": "v5.21.0",
        "name": "Fractalpus v5.21.0",
        "published_at": "2027-01-01T12:00:00Z",
        "html_url": "https://example.invalid/releases/v5.21.0",
        "body": "- Stability improvements\n- Faster startup\n",
    }
    _patch_cell_deps(monkeypatch, installed_version="5.21.0", release=release, plugin_root=tmp_path)

    rc_json = upgrade_cell.cmd_upgrade(_make_check_args(as_json=True, plugins_dir=tmp_path))
    assert rc_json == 0
    out_json = capsys.readouterr()
    payload = json.loads(out_json.out)

    assert payload["ok"] is True
    assert payload["offline"] is False
    assert payload["status"] == "up_to_date"
    assert payload["installed_version"] == "5.21.0"
    assert payload["latest_release"] == "v5.21.0"
    assert payload["update_available"] is False
    assert payload["upgrade_command"] == "fractalpus upgrade --latest"
    assert payload["auto_upgrade_hook_enabled"] is False
    assert payload["release_url"] == "https://example.invalid/releases/v5.21.0"
    assert payload["release_name"] == "Fractalpus v5.21.0"
    assert payload["published_at"] == "2027-01-01T12:00:00Z"
    assert payload["version_diff"] == "v5.21.0 (up to date)"
    assert "up to date" in payload["summary"].lower()
    assert payload["highlights"] == ["Stability improvements", "Faster startup"]
    assert "No upgrade needed." in payload["upgrade_preview"]

    rc_txt = upgrade_cell.cmd_upgrade(_make_check_args(as_json=False, plugins_dir=tmp_path))
    assert rc_txt == 0
    out_txt = capsys.readouterr()
    assert "version: v5.21.0 (up to date)" in out_txt.out
    assert "You are up to date on v5.21.0." in out_txt.out
    assert "Fractalpus v5.21.0 (2027-01-01T12:00:00Z)" in out_txt.out
    assert "  - Stability improvements" in out_txt.out
    assert "No upgrade needed." in out_txt.out
    assert out_txt.err == ""


def test_update_available_with_markdown_highlights_and_comment_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    body = (
        "<!-- internal release marker\n"
        "do not display -->\n"
        "## What's Changed\n\n\n\n"
        "- Added plain-English upgrade preview\n"
        "* Improved offline error messages\n"
        "1. Faster startup check\n"
    )
    release = {
        "tag_name": "v5.22.0",
        "name": "Beyond Horizon v5.22.0",
        "published_at": "2027-01-02T00:00:00Z",
        "html_url": "https://example.invalid/releases/v5.22.0",
        "body": body,
    }
    _patch_cell_deps(
        monkeypatch,
        installed_version="5.21.0",
        release=release,
        auto_hook=True,
        plugin_root=tmp_path,
    )

    rc_json = upgrade_cell.cmd_upgrade(_make_check_args(as_json=True, plugins_dir=tmp_path))
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is True
    assert payload["status"] == "update_available"
    assert payload["update_available"] is True
    assert payload["auto_upgrade_hook_enabled"] is True
    assert payload["version_diff"] == "v5.21.0 -> v5.22.0"
    assert payload["highlights"] == [
        "Added plain-English upgrade preview",
        "Improved offline error messages",
        "Faster startup check",
    ]
    assert "<!--" not in payload["changelog_preview"]
    assert "internal release marker" not in payload["changelog_preview"]
    assert "\n\n\n" not in payload["changelog_preview"]
    assert payload["upgrade_command"] == "fractalpus upgrade --latest"
    assert "fractalpus upgrade --latest" in payload["upgrade_preview"]

    rc_txt = upgrade_cell.cmd_upgrade(_make_check_args(as_json=False, plugins_dir=tmp_path))
    assert rc_txt == 0
    text = capsys.readouterr().out
    assert "version: v5.21.0 -> v5.22.0" in text
    assert "  - Added plain-English upgrade preview" in text
    assert "  - Improved offline error messages" in text
    assert "  - Faster startup check" in text
    assert "url: https://example.invalid/releases/v5.22.0" in text
    assert "upgrade: fractalpus upgrade --latest" in text
    assert "<!--" not in text


def test_update_available_empty_release_body_fallback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    release = {
        "tag_name": "v5.23.0",
        "html_url": "https://example.invalid/releases/v5.23.0",
        "body": "<!-- only comment -->\n   \n",
    }
    _patch_cell_deps(monkeypatch, installed_version="5.21.0", release=release, plugin_root=tmp_path)

    rc = upgrade_cell.cmd_upgrade(_make_check_args(as_json=False, plugins_dir=tmp_path))
    assert rc == 0
    out = capsys.readouterr().out
    assert "version: v5.21.0 -> v5.23.0" in out
    assert "No release notes were published for this release." in out
    assert "upgrade: fractalpus upgrade --latest" in out


def test_ahead_of_latest_status(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    release = {
        "tag_name": "v5.20.0",
        "html_url": "https://example.invalid/releases/v5.20.0",
        "body": "- Previous release notes\n",
    }
    _patch_cell_deps(monkeypatch, installed_version="5.21.3", release=release, plugin_root=tmp_path)

    rc_json = upgrade_cell.cmd_upgrade(_make_check_args(as_json=True, plugins_dir=tmp_path))
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["status"] == "ahead_of_latest"
    assert payload["update_available"] is False
    assert payload["version_diff"] == "v5.21.3 (ahead of v5.20.0)"
    assert "ahead" in payload["summary"].lower()

    rc_txt = upgrade_cell.cmd_upgrade(_make_check_args(as_json=False, plugins_dir=tmp_path))
    assert rc_txt == 0
    out = capsys.readouterr().out
    assert "v5.21.3 (ahead of v5.20.0)" in out
    assert "No upgrade needed (already ahead of latest release)." in out


@pytest.mark.parametrize(
    "exc",
    [
        urllib.error.URLError("DNS lookup failed"),
        TimeoutError("timed out waiting for GitHub Releases"),
    ],
)
def test_offline_graceful_degradation_json_and_text(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    exc: Exception,
) -> None:
    _patch_cell_deps(monkeypatch, installed_version="5.21.0", fetch_error=exc, plugin_root=tmp_path)

    rc_json = upgrade_cell.cmd_upgrade(_make_check_args(as_json=True, plugins_dir=tmp_path))
    assert rc_json == 1
    out_json = capsys.readouterr()
    payload = json.loads(out_json.out)
    assert payload["ok"] is False
    assert payload["offline"] is True
    assert payload["status"] == "offline"
    assert payload["installed_version"] == "5.21.0"
    assert payload["latest_release"] == ""
    assert payload["update_available"] is False
    assert payload["upgrade_command"] == "fractalpus upgrade --latest"
    assert payload["error"]
    assert "offline" in payload["summary"].lower()

    rc_txt = upgrade_cell.cmd_upgrade(_make_check_args(as_json=False, plugins_dir=tmp_path))
    assert rc_txt == 1
    out_txt = capsys.readouterr()
    assert out_txt.out == ""
    assert "status: offline" in out_txt.err
    assert "installed: 5.21.0" in out_txt.err
    assert "was not changed" in out_txt.err


def test_check_has_zero_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo"
    plugins_dir = tmp_path / "plugins"
    repo_dir.mkdir()
    plugins_dir.mkdir()

    def _forbid_subprocess(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("subprocess.run must not be called during upgrade --check")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    _patch_cell_deps(
        monkeypatch,
        installed_version="5.21.0",
        release={"tag_name": "v5.22.0", "body": "- New feature\n"},
        plugin_root=repo_dir,
    )

    rc = upgrade_cell.cmd_upgrade(
        _make_check_args(as_json=True, plugins_dir=plugins_dir, repo=repo_dir)
    )
    assert rc == 0
    assert list(repo_dir.iterdir()) == []
    assert list(plugins_dir.iterdir()) == []


@pytest.mark.parametrize(
    ("latest", "from_github"),
    [(False, False), (True, False), (False, True), (True, True)],
)
def test_upgrade_cmd_routes_check_without_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    latest: bool,
    from_github: bool,
) -> None:
    calls: list[str] = []

    class _FakeCli:
        def cmd_upgrade(self, args: argparse.Namespace) -> int:
            calls.append(f"cli_upgrade:check={args.check}")
            return 0

    monkeypatch.setattr(upgrade_cmd, "get_cli_module", lambda: _FakeCli())
    monkeypatch.setattr(
        upgrade_cmd,
        "_should_run_day0_awakening",
        lambda _a: (_ for _ in ()).throw(
            AssertionError("_should_run_day0_awakening must not be called for --check")
        ),
    )
    monkeypatch.setattr(
        upgrade_cmd,
        "_refresh_gh_binaries",
        lambda **_kw: (_ for _ in ()).throw(
            AssertionError("_refresh_gh_binaries must not be called for --check")
        ),
    )
    monkeypatch.setattr(
        upgrade_cmd,
        "_refresh_native_blood_binaries",
        lambda **_kw: (_ for _ in ()).throw(
            AssertionError("_refresh_native_blood_binaries must not be called for --check")
        ),
    )
    monkeypatch.setattr(
        upgrade_cmd,
        "_run_live_release_gate",
        lambda **_kw: (_ for _ in ()).throw(
            AssertionError("_run_live_release_gate must not be called for --check")
        ),
    )

    args = _make_check_args(latest=latest, from_github=from_github)
    rc = upgrade_cmd.cmd_upgrade(args)
    assert rc == 0
    assert calls == ["cli_upgrade:check=True"]


def test_unknown_version_comparison_helper() -> None:
    payload = _upgrade_helpers.build_upgrade_check_payload(
        installed_version="dev",
        release={"tag_name": "", "body": "Plain summary line."},
        parse_ver_fn=lambda _v: (),
    )
    assert payload["ok"] is True
    assert payload["status"] == "unknown"
    assert payload["update_available"] is False
    assert payload["highlights"] == ["Plain summary line."]
    rendered = _upgrade_helpers.format_upgrade_check_text(payload)
    assert "Could not reliably compare" in rendered
    assert "Plain summary line." in rendered
