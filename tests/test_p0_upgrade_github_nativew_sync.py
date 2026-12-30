"""Behavioral tests for #5458: fractalpus-nativew.exe sync and wheel plugin root preference on --from-github."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.commands.cli_cells import upgrade_github_cell


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._buf = io.BytesIO(body)

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _make_urlopen_router(url_map: dict[str, bytes]):
    def _fake_urlopen(req_or_url: Any, timeout: float = 15.0) -> _FakeHTTPResponse:
        url = req_or_url.full_url if hasattr(req_or_url, "full_url") else str(req_or_url)
        if url not in url_map:
            raise AssertionError(f"Unexpected URL requested: {url}")
        return _FakeHTTPResponse(url_map[url])

    return _fake_urlopen


def _make_gh_args(repo_dir: Path, *, dry_run: bool = False, mode: str = "copy") -> argparse.Namespace:
    return argparse.Namespace(
        repo=str(repo_dir),
        ref="v5.20.1",
        dry_run=dry_run,
        auto_upgrade=False,
        allow_unverified_source=False,
        all_repos=False,
        force=False,
        mode=mode,
        migrate_legacy=False,
        json=True,
    )


def test_match_native_excludes_nativew_and_matches_windows_nativew(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    assets = [
        "fractalpus-nativew-windows-x86_64.exe",
        "fractalpus-native-windows-x86_64.exe",
        "SHA256SUMS.txt",
    ]
    assert upgrade_github_cell._match_native_asset_name(assets) == "fractalpus-native-windows-x86_64.exe"
    assert upgrade_github_cell._match_nativew_asset_name(assets) == "fractalpus-nativew-windows-x86_64.exe"
    assert upgrade_github_cell._match_nativew_asset_name(["fractalpus-nativew.exe"]) == "fractalpus-nativew.exe"

    monkeypatch.setattr(sys, "platform", "linux")
    assert upgrade_github_cell._match_nativew_asset_name(assets) is None


def test_refresh_native_and_nativew_verifies_sha256_and_installs_all_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_REFRESH", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN_DIR", raising=False)

    fake_home = tmp_path / "home"
    fake_local_appdata = fake_home / "AppData" / "Local"
    fake_plugins = tmp_path / "plugins"
    secondary_slot = tmp_path / "secondary_slot"
    fake_py = tmp_path / "venv" / "python.exe"
    fake_py.parent.mkdir(parents=True, exist_ok=True)
    fake_py.write_bytes(b"fake-python")

    monkeypatch.setenv("LOCALAPPDATA", str(fake_local_appdata))
    monkeypatch.setattr(sys, "executable", str(fake_py))
    monkeypatch.setattr(upgrade_github_cell.shutil, "which", lambda _name: None)

    native_bytes = b"MZ-real-console-native-payload"
    nativew_bytes = b"MZ-real-gui-subsystem2-nativew-payload"
    native_sha = hashlib.sha256(native_bytes).hexdigest()
    nativew_sha = hashlib.sha256(nativew_bytes).hexdigest()

    release_payload = {
        "assets": [
            {
                "name": "fractalpus-nativew-windows-x86_64.exe",
                "browser_download_url": "https://example.invalid/nativew.exe",
            },
            {
                "name": "fractalpus-native-windows-x86_64.exe",
                "browser_download_url": "https://example.invalid/native.exe",
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": "https://example.invalid/SHA256SUMS.txt",
            },
        ]
    }
    sums_text = (
        f"{native_sha}  fractalpus-native-windows-x86_64.exe\n"
        f"{nativew_sha}  fractalpus-nativew-windows-x86_64.exe\n"
    ).encode()

    url_map = {
        "https://api.github.com/repos/josh-p-dev/Fractalpus/releases/tags/v5.20.1": json.dumps(release_payload).encode("utf-8"),
        "https://example.invalid/SHA256SUMS.txt": sums_text,
        "https://example.invalid/native.exe": native_bytes,
        "https://example.invalid/nativew.exe": nativew_bytes,
    }

    with patch.object(upgrade_github_cell.urllib.request, "urlopen", side_effect=_make_urlopen_router(url_map)):
        rep = upgrade_github_cell._refresh_native_binary_from_release(
            "josh-p-dev/Fractalpus",
            "v5.20.1",
            plugins_dir=fake_plugins,
            home_dir=fake_home,
            extra_slots=[secondary_slot],
        )

    assert rep["ok"] is True
    assert rep["hard_fail"] is False
    assert rep["asset"] == "fractalpus-native-windows-x86_64.exe"
    assert rep["sha256"] == native_sha
    assert rep["nativew_installed"] is True
    assert rep["nativew_asset"] == "fractalpus-nativew-windows-x86_64.exe"
    assert rep["nativew_sha256"] == nativew_sha

    expected_slots = [
        fake_py.parent,
        fake_home / ".local" / "bin",
        fake_local_appdata / "fractalpus" / "bin",
        fake_plugins / "fractalpus" / ".ops" / "native",
        secondary_slot,
    ]
    for slot in expected_slots:
        native_file = slot / "fractalpus-native.exe"
        nativew_file = slot / "fractalpus-nativew.exe"
        assert native_file.is_file(), f"missing native in {slot}"
        assert nativew_file.is_file(), f"missing nativew in {slot}"
        assert native_file.read_bytes() == native_bytes
        assert nativew_file.read_bytes() == nativew_bytes
        assert str(native_file) in rep["installed_paths"]
        assert str(nativew_file) in rep["nativew_paths"]


def test_refresh_nativew_accepts_short_name_in_sha256sums(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_REFRESH", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN_DIR", raising=False)

    fake_home = tmp_path / "home"
    fake_plugins = tmp_path / "plugins"
    fake_py = tmp_path / "venv" / "python.exe"
    fake_py.parent.mkdir(parents=True, exist_ok=True)
    fake_py.write_bytes(b"fake-python")

    monkeypatch.setenv("LOCALAPPDATA", str(fake_home / "AppData" / "Local"))
    monkeypatch.setattr(sys, "executable", str(fake_py))
    monkeypatch.setattr(upgrade_github_cell.shutil, "which", lambda _name: None)

    native_bytes = b"MZ-native-console"
    nativew_bytes = b"MZ-nativew-short-sum"
    native_sha = hashlib.sha256(native_bytes).hexdigest()
    nativew_sha = hashlib.sha256(nativew_bytes).hexdigest()

    release_payload = {
        "assets": [
            {
                "name": "fractalpus-native-windows-x86_64.exe",
                "browser_download_url": "https://example.invalid/native.exe",
            },
            {
                "name": "fractalpus-nativew-windows-x86_64.exe",
                "browser_download_url": "https://example.invalid/nativew.exe",
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": "https://example.invalid/SHA256SUMS.txt",
            },
        ]
    }
    sums_text = (
        f"{native_sha}  fractalpus-native-windows-x86_64.exe\n"
        f"{nativew_sha}  fractalpus-nativew.exe\n"
    ).encode()

    url_map = {
        "https://api.github.com/repos/josh-p-dev/Fractalpus/releases/tags/v5.20.1": json.dumps(release_payload).encode("utf-8"),
        "https://example.invalid/SHA256SUMS.txt": sums_text,
        "https://example.invalid/native.exe": native_bytes,
        "https://example.invalid/nativew.exe": nativew_bytes,
    }

    with patch.object(upgrade_github_cell.urllib.request, "urlopen", side_effect=_make_urlopen_router(url_map)):
        rep = upgrade_github_cell._refresh_native_binary_from_release(
            "josh-p-dev/Fractalpus",
            "v5.20.1",
            plugins_dir=fake_plugins,
            home_dir=fake_home,
        )

    assert rep["ok"] is True
    assert rep["nativew_installed"] is True
    assert rep["nativew_sha256"] == nativew_sha
    assert (fake_plugins / "fractalpus" / ".ops" / "native" / "fractalpus-nativew.exe").read_bytes() == nativew_bytes


def test_refresh_nativew_sha256_mismatch_fails_closed_and_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_REFRESH", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN_DIR", raising=False)

    fake_home = tmp_path / "home"
    fake_plugins = tmp_path / "plugins"
    fake_py = tmp_path / "venv" / "python.exe"
    fake_py.parent.mkdir(parents=True, exist_ok=True)
    fake_py.write_bytes(b"fake-python")

    monkeypatch.setenv("LOCALAPPDATA", str(fake_home / "AppData" / "Local"))
    monkeypatch.setattr(sys, "executable", str(fake_py))
    monkeypatch.setattr(upgrade_github_cell.shutil, "which", lambda _name: None)

    native_bytes = b"MZ-valid-native"
    nativew_bytes = b"MZ-tampered-nativew"
    native_sha = hashlib.sha256(native_bytes).hexdigest()
    wrong_nativew_sha = "a" * 64

    release_payload = {
        "assets": [
            {
                "name": "fractalpus-native-windows-x86_64.exe",
                "browser_download_url": "https://example.invalid/native.exe",
            },
            {
                "name": "fractalpus-nativew-windows-x86_64.exe",
                "browser_download_url": "https://example.invalid/nativew.exe",
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": "https://example.invalid/SHA256SUMS.txt",
            },
        ]
    }
    sums_text = (
        f"{native_sha}  fractalpus-native-windows-x86_64.exe\n"
        f"{wrong_nativew_sha}  fractalpus-nativew-windows-x86_64.exe\n"
    ).encode()

    url_map = {
        "https://api.github.com/repos/josh-p-dev/Fractalpus/releases/tags/v5.20.1": json.dumps(release_payload).encode("utf-8"),
        "https://example.invalid/SHA256SUMS.txt": sums_text,
        "https://example.invalid/native.exe": native_bytes,
        "https://example.invalid/nativew.exe": nativew_bytes,
    }

    with patch.object(upgrade_github_cell.urllib.request, "urlopen", side_effect=_make_urlopen_router(url_map)):
        rep = upgrade_github_cell._refresh_native_binary_from_release(
            "josh-p-dev/Fractalpus",
            "v5.20.1",
            plugins_dir=fake_plugins,
            home_dir=fake_home,
        )

    assert rep["ok"] is False
    assert rep["hard_fail"] is True
    assert "nativew_binary_sha256_mismatch" in rep["error"]
    assert not (fake_py.parent / "fractalpus-native.exe").exists()
    assert not (fake_py.parent / "fractalpus-nativew.exe").exists()
    assert not (fake_plugins / "fractalpus" / ".ops" / "native" / "fractalpus-native.exe").exists()
    assert not (fake_plugins / "fractalpus" / ".ops" / "native" / "fractalpus-nativew.exe").exists()


def test_refresh_pre_v519_release_without_nativew_warns_non_fatally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_REFRESH", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN_DIR", raising=False)

    fake_home = tmp_path / "home"
    fake_plugins = tmp_path / "plugins"
    fake_py = tmp_path / "venv" / "python.exe"
    fake_py.parent.mkdir(parents=True, exist_ok=True)
    fake_py.write_bytes(b"fake-python")

    monkeypatch.setenv("LOCALAPPDATA", str(fake_home / "AppData" / "Local"))
    monkeypatch.setattr(sys, "executable", str(fake_py))
    monkeypatch.setattr(upgrade_github_cell.shutil, "which", lambda _name: None)

    native_bytes = b"MZ-legacy-pre-519-native"
    native_sha = hashlib.sha256(native_bytes).hexdigest()

    release_payload = {
        "assets": [
            {
                "name": "fractalpus-native-windows-x86_64.exe",
                "browser_download_url": "https://example.invalid/native.exe",
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": "https://example.invalid/SHA256SUMS.txt",
            },
        ]
    }
    sums_text = f"{native_sha}  fractalpus-native-windows-x86_64.exe\n".encode()

    url_map = {
        "https://api.github.com/repos/josh-p-dev/Fractalpus/releases/tags/v5.18.0": json.dumps(release_payload).encode("utf-8"),
        "https://example.invalid/SHA256SUMS.txt": sums_text,
        "https://example.invalid/native.exe": native_bytes,
    }

    with patch.object(upgrade_github_cell.urllib.request, "urlopen", side_effect=_make_urlopen_router(url_map)):
        rep = upgrade_github_cell._refresh_native_binary_from_release(
            "josh-p-dev/Fractalpus",
            "v5.18.0",
            plugins_dir=fake_plugins,
            home_dir=fake_home,
        )

    assert rep["ok"] is True
    assert rep["hard_fail"] is False
    assert rep["nativew_installed"] is False
    assert rep["nativew_warning"] == "nativew_asset_absent_in_release"
    assert "nativew_asset_absent_in_release" in rep["warnings"]
    assert (fake_plugins / "fractalpus" / ".ops" / "native" / "fractalpus-native.exe").read_bytes() == native_bytes


def test_resolve_from_github_plugin_root_prefers_wheel_over_git_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    git_checkout = tmp_path / "repo_checkout"
    (git_checkout / ".git").mkdir(parents=True)
    (git_checkout / "worktrees").mkdir(parents=True)
    (git_checkout / "plugin.json").write_text('{"name":"fractalpus","version":"5.19.0"}', encoding="utf-8")

    wheel_root = tmp_path / "site-packages" / "fractalpus" / "_plugin_root"
    wheel_root.mkdir(parents=True)
    (wheel_root / "plugin.json").write_text('{"name":"fractalpus","version":"5.20.1"}', encoding="utf-8")

    with patch.object(upgrade_github_cell, "_find_wheel_plugin_root", return_value=wheel_root.resolve()):
        resolved = upgrade_github_cell._resolve_from_github_plugin_root(lambda: git_checkout)
    assert resolved == wheel_root.resolve()

    seen_plugin_roots: list[Path] = []

    def _fake_refresh(*, plugin_root: Path, plugins_dir: Path, mode: str, dry_run: bool) -> dict[str, Any]:
        seen_plugin_roots.append(plugin_root)
        return {"status": "planned", "changed": True, "reason": "dry-run", "install_mode_after": mode}

    args = _make_gh_args(git_checkout, dry_run=True)
    with (
        patch.object(upgrade_github_cell, "_find_wheel_plugin_root", return_value=wheel_root.resolve()),
        patch.object(upgrade_github_cell, "_cli_attr", side_effect=lambda name, default: {
            "_resolve_github_ref": lambda _repo, _ref: {"ok": True, "commit_sha": "abc1234567890"},
            "_resolve_verified_release_wheel_spec": lambda _repo, _ref, **kw: {
                "ok": True,
                "package_spec": "fractalpus-5.20.1-py3-none-any.whl",
                "wheel_sha256_verified": True,
                "install_source": "release_wheel",
                "wheel_sha256": "b" * 64,
                "verified_wheel_path": "",
            },
            "find_plugin_root": lambda: git_checkout,
            "get_plugin_version": lambda _root=None: "5.20.1",
            "_refresh_plugin_install": _fake_refresh,
        }.get(name, default)),
    ):
        rc = upgrade_github_cell._cmd_upgrade_from_github(args, plugins_dir=tmp_path / "plugins")

    assert rc == 0
    assert seen_plugin_roots == [wheel_root.resolve()]
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
    assert out["status"] == "planned_upgrade"


def test_cmd_upgrade_from_github_end_to_end_with_wheel_and_nativew_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_REFRESH", raising=False)
    monkeypatch.delenv("FRACTALPUS_NATIVE_BIN_DIR", raising=False)

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir(parents=True)

    wheel_root = tmp_path / "site-packages" / "fractalpus" / "_plugin_root"
    wheel_root.mkdir(parents=True)
    (wheel_root / "plugin.json").write_text('{"name":"fractalpus","version":"5.20.1"}', encoding="utf-8")

    whl = tmp_path / "fractalpus-5.20.1-py3-none-any.whl"
    whl_bytes = b"verified-wheel-bytes-5458"
    whl.write_bytes(whl_bytes)
    whl_sha = hashlib.sha256(whl_bytes).hexdigest()

    native_refresh_receipt = {
        "ok": True,
        "skipped": False,
        "hard_fail": False,
        "asset": "fractalpus-native-windows-x86_64.exe",
        "installed_path": str(plugins_dir / "fractalpus" / ".ops" / "native" / "fractalpus-native.exe"),
        "installed_paths": [str(plugins_dir / "fractalpus" / ".ops" / "native" / "fractalpus-native.exe")],
        "sha256": "c" * 64,
        "nativew_installed": True,
        "nativew_asset": "fractalpus-nativew-windows-x86_64.exe",
        "nativew_sha256": "d" * 64,
        "nativew_paths": [str(plugins_dir / "fractalpus" / ".ops" / "native" / "fractalpus-nativew.exe")],
    }

    captured_plugins_dir: list[Path | None] = []

    def _fake_native_refresh(repo_slug: str, ref: str, *, plugins_dir: Path | None = None, **kw: Any) -> dict[str, Any]:
        captured_plugins_dir.append(plugins_dir)
        return native_refresh_receipt

    def _fake_apply_tx(*, live_dir: Path, apply_fn: Any, canary_fn: Any, **kw: Any) -> dict[str, Any]:
        res = apply_fn()
        if not res.get("ok"):
            return {"ok": False, "error": res.get("error", "apply_failed"), "canary_ok": False, "rolled_back": False, "rollback_ok": False}
        c_res = canary_fn()
        return {
            "ok": bool(c_res.get("ok")),
            "canary_ok": bool(c_res.get("canary_ok")),
            "canary_score": str(c_res.get("score") or "5/5"),
            "probes": c_res.get("probes") or {},
            "rolled_back": False,
            "rollback_ok": False,
        }

    def _fake_refresh_plugin(*, plugin_root: Path, plugins_dir: Path, mode: str, dry_run: bool) -> dict[str, Any]:
        assert plugin_root == wheel_root.resolve()
        return {"status": "refreshed", "changed": True, "reason": "ok", "install_mode_after": "symlink"}

    fake_proc = type("_P", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    args = _make_gh_args(repo_dir, dry_run=False, mode="copy")
    with (
        patch.object(upgrade_github_cell, "_find_wheel_plugin_root", return_value=wheel_root.resolve()),
        patch.object(upgrade_github_cell, "_refresh_native_binary_from_release", side_effect=_fake_native_refresh),
        patch.object(upgrade_github_cell, "_sync_wheel_across_other_pythons", return_value={"ok": True, "skipped": True}),
        patch.object(upgrade_github_cell, "apply_upgrade_with_canary_rollback", side_effect=_fake_apply_tx),
        patch.object(upgrade_github_cell.subprocess, "run", return_value=fake_proc),
        patch("fractalpus.hook_isolation_canary.run_hook_isolation_canary", return_value={"ok": True}),
        patch.object(upgrade_github_cell, "_cli_attr", side_effect=lambda name, default: {
            "_resolve_github_ref": lambda _repo, _ref: {"ok": True, "commit_sha": "deadbeef1234"},
            "_resolve_verified_release_wheel_spec": lambda _repo, _ref, **kw: {
                "ok": True,
                "package_spec": str(whl),
                "wheel_sha256_verified": True,
                "install_source": "release_wheel",
                "wheel_sha256": whl_sha,
                "verified_wheel_path": str(whl),
            },
            "_pip_install_from_github": lambda _spec, **kw: (True, "installed"),
            "find_plugin_root": upgrade_github_cell.find_plugin_root,
            "get_plugin_version": lambda _root=None: "5.20.1",
            "_refresh_plugin_install": _fake_refresh_plugin,
            "_run_doctor_subprocess": lambda **kw: {"ok": True, "checks": []},
            "_try_load_migrations_module": lambda: None,
            "_sync_repo_lockfile": lambda _r, _p, **kw: (repo_dir / ".ops" / "fractalpus.lock.json", True),
        }.get(name, default)),
    ):
        rc = upgrade_github_cell._cmd_upgrade_from_github(args, plugins_dir=plugins_dir)

    assert rc == 0
    assert captured_plugins_dir == [plugins_dir]
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["native_refresh"]["ok"] is True
    assert out["native_refresh"]["nativew_installed"] is True
    assert out["native_refresh"]["nativew_asset"] == "fractalpus-nativew-windows-x86_64.exe"
