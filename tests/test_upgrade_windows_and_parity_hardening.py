"""Behavioral tests for Windows upgrade, parity split-brain, plugin recovery, and clean imports (Ticket #5085)."""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.commands.cli_cells import upgrade_github_cell
from fractalpus.doctor_cells import native_blood
from fractalpus.local_self_upgrade import _run_git
from fractalpus.plugin_recovery import (
    _quarantine_path,
    backup_path,
    evict_shadow_plugin_dirs,
    staging_path,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

_FIVE_MODIFIED_MODULES: tuple[Path, ...] = (
    REPO_ROOT / "fractalpus" / "commands" / "cli_cells" / "upgrade_github_cell.py",
    REPO_ROOT / "fractalpus" / "local_self_upgrade.py",
    REPO_ROOT / "fractalpus" / "plugin_recovery.py",
    REPO_ROOT / "fractalpus" / "doctor_cells" / "native_blood.py",
    REPO_ROOT / "fractalpus" / "doctor.py",
)


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._buf = io.BytesIO(body)

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> bool:
        return False


def _make_gh_args(repo_dir: Path, *, mode: str = "copy") -> argparse.Namespace:
    return argparse.Namespace(
        repo=str(repo_dir),
        ref="v1.2.3",
        dry_run=False,
        auto_upgrade=False,
        allow_unverified_source=False,
        all_repos=False,
        force=False,
        mode=mode,
        migrate_legacy=False,
        json=True,
    )


def _create_fake_wheel(tmp_path: Path, name: str = "fractalpus-1.2.3-py3-none-any.whl") -> tuple[Path, str]:
    whl = tmp_path / name
    data = b"fake-wheel-payload-for-ticket-5085"
    whl.write_bytes(data)
    return whl, hashlib.sha256(data).hexdigest()


# ---------------------------------------------------------------------------
# 1. _cmd_upgrade_from_github hardening
# ---------------------------------------------------------------------------


def test_overlay_plugin_copy_retries_winerror32_prunes_stale_and_preserves_ops(tmp_path: Path) -> None:
    src = tmp_path / "src_plugin"
    dst = tmp_path / "plugins" / "fractalpus"
    (src / "fractalpus").mkdir(parents=True)
    (src / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "2.0.0"}), encoding="utf-8")
    (src / "fractalpus" / "__init__.py").write_text('__version__ = "2.0.0"\n', encoding="utf-8")

    (dst / "fractalpus").mkdir(parents=True)
    (dst / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "1.0.0"}), encoding="utf-8")
    (dst / "fractalpus" / "stale_old_module.py").write_text("OLD = True\n", encoding="utf-8")
    (dst / "stale_dir").mkdir()
    (dst / "stale_dir" / "leftover.txt").write_text("leftover", encoding="utf-8")
    ops_marker = dst / ".ops" / "runtime_state.json"
    ops_marker.parent.mkdir(parents=True)
    ops_marker.write_text('{"keep": true}\n', encoding="utf-8")

    from fractalpus import local_self_upgrade as lsu

    real_sync = lsu._sync_tree_in_place
    calls = 0

    def _flaky_sync(s: Path, d: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            err = OSError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        real_sync(s, d)

    with (
        patch.object(lsu, "_sync_tree_in_place", side_effect=_flaky_sync),
        patch("fractalpus.commands.cli_cells.upgrade_github_cell.time.sleep"),
    ):
        ok, msg = upgrade_github_cell._overlay_plugin_copy_with_retries(src, dst, max_attempts=3, backoff_seconds=0.0)

    assert ok is True
    assert "attempt 2/3" in msg
    assert calls == 2
    assert json.loads((dst / "plugin.json").read_text(encoding="utf-8"))["version"] == "2.0.0"
    assert not (dst / "fractalpus" / "stale_old_module.py").exists()
    assert not (dst / "stale_dir").exists()
    assert ops_marker.is_file()
    assert json.loads(ops_marker.read_text(encoding="utf-8")) == {"keep": True}


def test_copy_mode_refresh_stamps_absolute_sys_executable_in_hooks_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    plugins_dir = tmp_path / "plugins"
    live_dir = plugins_dir / "fractalpus"
    live_dir.mkdir(parents=True)
    (live_dir / ".fractalpus-managed").write_text("managed\n", encoding="utf-8")
    (live_dir / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "1.2.3"}), encoding="utf-8")
    hooks_file = live_dir / "hooks.json"
    hooks_file.write_text(
        json.dumps({"hooks": {"PreToolUse": [{"type": "command", "command": "python -m fractalpus.hook"}]}}),
        encoding="utf-8",
    )

    whl_path, whl_sha = _create_fake_wheel(tmp_path)
    args = _make_gh_args(repo_dir, mode="copy")

    with (
        patch.object(upgrade_github_cell, "_resolve_github_ref", return_value={"ok": True, "commit_sha": "a" * 40}),
        patch.object(
            upgrade_github_cell,
            "_resolve_verified_release_wheel_spec",
            return_value={
                "ok": True,
                "package_spec": str(whl_path),
                "wheel_sha256_verified": True,
                "install_source": "release_wheel",
                "wheel_sha256": whl_sha,
                "verified_wheel_path": str(whl_path),
            },
        ),
        patch.object(upgrade_github_cell, "_pip_install_from_github", return_value=(True, "installed")),
        patch.object(upgrade_github_cell, "find_plugin_root", return_value=live_dir),
        patch.object(upgrade_github_cell, "get_plugin_version", return_value="1.2.3"),
        patch.object(
            upgrade_github_cell,
            "_refresh_plugin_install",
            return_value={
                "status": "refreshed",
                "changed": True,
                "install_mode_after": "copy",
                "reason": "ok",
            },
        ),
        patch.object(upgrade_github_cell, "_sync_wheel_across_other_pythons", return_value={"ok": True, "skipped": True}),
        patch.object(
            upgrade_github_cell,
            "_refresh_native_binary_from_release",
            return_value={"ok": True, "skipped": True, "hard_fail": False},
        ),
        patch.object(upgrade_github_cell, "_try_load_migrations_module", return_value=None),
        patch.object(upgrade_github_cell, "_sync_repo_lockfile", return_value=(repo_dir / ".ops" / "fractalpus.lock.json", True)),
        patch.object(upgrade_github_cell, "_run_doctor_subprocess", return_value={"ok": True, "checks": []}),
        patch("fractalpus.hook_isolation_canary.run_hook_isolation_canary", return_value={"ok": True}),
        patch(
            "fractalpus.commands.cli_cells.upgrade_github_cell.subprocess.run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        ),
    ):
        rc = upgrade_github_cell._cmd_upgrade_from_github(args, plugins_dir=plugins_dir)

    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["plugin_refresh"]["hooks_stamped"]["ok"] is True
    stamped_cmd = json.loads(hooks_file.read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0]["command"]
    assert sys.executable in stamped_cmd or Path(sys.executable).name.lower() in stamped_cmd.lower()


def test_sync_wheel_across_other_pythons_skips_current_and_windowsapps_stub(tmp_path: Path) -> None:
    whl_path, _ = _create_fake_wheel(tmp_path)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    other_py = str(tmp_path / "other_python" / "python.exe")
    stub_py = str(tmp_path / "AppData" / "Local" / "Microsoft" / "WindowsApps" / "python.exe")
    recorded: list[str] = []

    from fractalpus import local_self_upgrade as lsu

    def _fake_discover(*, repo_root: Path) -> list[str]:
        return [sys.executable, other_py]

    def _fake_install(wheel: str, interps: list[str], expected_version: str | None = None) -> list[dict[str, Any]]:
        recorded.extend(interps)
        return [{"interpreter": p, "ok": True} for p in interps]

    # Also verify _is_windows_apps_stub directly filters WindowsApps stubs.
    assert lsu._is_windows_apps_stub(stub_py) is True
    assert lsu._is_windows_apps_stub(other_py) is False

    with (
        patch.object(lsu, "discover_local_python_interpreters", side_effect=_fake_discover),
        patch.object(lsu, "install_wheel_across_interpreters", side_effect=_fake_install),
    ):
        res = upgrade_github_cell._sync_wheel_across_other_pythons(
            str(whl_path), repo_dir=repo_dir, expected_version="1.2.3"
        )

    assert res["ok"] is True
    assert res["skipped"] is False
    assert recorded == [other_py]
    assert sys.executable not in recorded


def test_refresh_native_binary_skips_when_platform_asset_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_REFRESH", raising=False)
    other_plat = "linux" if sys.platform == "win32" else "windows"
    release_json = json.dumps(
        {
            "assets": [
                {
                    "name": f"fractalpus-native-{other_plat}-x86_64.bin",
                    "browser_download_url": "https://example.invalid/other",
                }
            ]
        }
    ).encode("utf-8")

    with patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(release_json)):
        res = upgrade_github_cell._refresh_native_binary_from_release("org/repo", "v1.2.3")

    assert res["ok"] is True
    assert res["skipped"] is True
    assert res["hard_fail"] is False
    assert res["reason"] == "platform_native_asset_absent"


def test_refresh_native_binary_hard_fails_on_sha256_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_SKIP_NATIVE_REFRESH", raising=False)
    plat = "windows" if sys.platform == "win32" else ("darwin" if sys.platform == "darwin" else "linux")
    asset_name = f"fractalpus-native-{plat}-x86_64"
    wrong_sha = "0" * 64
    release_json = json.dumps(
        {
            "assets": [
                {"name": asset_name, "browser_download_url": "https://example.invalid/bin"},
                {"name": "SHA256SUMS.txt", "browser_download_url": "https://example.invalid/sums"},
            ]
        }
    ).encode("utf-8")
    sums_txt = f"{wrong_sha}  {asset_name}\n".encode()
    bin_bytes = b"tampered-native-binary"

    def _fake_urlopen(req_or_url: Any, timeout: float = 15.0) -> _FakeHTTPResponse:
        url = req_or_url.full_url if hasattr(req_or_url, "full_url") else str(req_or_url)
        if "api.github.com" in url:
            return _FakeHTTPResponse(release_json)
        if url.endswith("/sums"):
            return _FakeHTTPResponse(sums_txt)
        return _FakeHTTPResponse(bin_bytes)

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        res = upgrade_github_cell._refresh_native_binary_from_release("org/repo", "v1.2.3")

    assert res["ok"] is False
    assert res["hard_fail"] is True
    assert "native_binary_sha256_mismatch" in res["error"]


def test_canary_does_not_rollback_on_unrelated_doctor_warnings_but_rolls_back_on_probe_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    plugins_dir = tmp_path / "plugins"
    live_dir = plugins_dir / "fractalpus"
    live_dir.mkdir(parents=True)
    (live_dir / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "1.2.3"}), encoding="utf-8")
    whl_path, whl_sha = _create_fake_wheel(tmp_path)

    # Case A: doctor returns ok=False (unrelated repo warning), but all canary probes pass -> NO rollback.
    with (
        patch.object(upgrade_github_cell, "_resolve_github_ref", return_value={"ok": True, "commit_sha": "b" * 40}),
        patch.object(
            upgrade_github_cell,
            "_resolve_verified_release_wheel_spec",
            return_value={
                "ok": True,
                "package_spec": str(whl_path),
                "wheel_sha256_verified": True,
                "install_source": "release_wheel",
                "wheel_sha256": whl_sha,
                "verified_wheel_path": str(whl_path),
            },
        ),
        patch.object(upgrade_github_cell, "_pip_install_from_github", return_value=(True, "installed")),
        patch.object(upgrade_github_cell, "find_plugin_root", return_value=live_dir),
        patch.object(upgrade_github_cell, "get_plugin_version", return_value="1.2.3"),
        patch.object(
            upgrade_github_cell,
            "_refresh_plugin_install",
            return_value={"status": "unchanged", "changed": False, "install_mode_after": "editable", "reason": "ok"},
        ),
        patch.object(upgrade_github_cell, "_sync_wheel_across_other_pythons", return_value={"ok": True, "skipped": True}),
        patch.object(
            upgrade_github_cell,
            "_refresh_native_binary_from_release",
            return_value={"ok": True, "skipped": True, "hard_fail": False},
        ),
        patch.object(upgrade_github_cell, "_try_load_migrations_module", return_value=None),
        patch.object(upgrade_github_cell, "_sync_repo_lockfile", return_value=(repo_dir / ".ops" / "fractalpus.lock.json", True)),
        patch.object(
            upgrade_github_cell,
            "_run_doctor_subprocess",
            return_value={"ok": False, "checks": [{"id": "worktree.dirty", "status": "warn"}]},
        ),
        patch("fractalpus.hook_isolation_canary.run_hook_isolation_canary", return_value={"ok": True}),
        patch(
            "fractalpus.commands.cli_cells.upgrade_github_cell.subprocess.run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        ),
    ):
        upgrade_github_cell._cmd_upgrade_from_github(_make_gh_args(repo_dir), plugins_dir=plugins_dir)

    out_a = json.loads(capsys.readouterr().out)
    assert out_a["ok"] is True
    assert out_a["canary_ok"] is True
    assert out_a["rolled_back"] is False

    # Case B: canary probe fails -> DOES genuinely roll back.
    with (
        patch.object(upgrade_github_cell, "_resolve_github_ref", return_value={"ok": True, "commit_sha": "c" * 40}),
        patch.object(
            upgrade_github_cell,
            "_resolve_verified_release_wheel_spec",
            return_value={
                "ok": True,
                "package_spec": str(whl_path),
                "wheel_sha256_verified": True,
                "install_source": "release_wheel",
                "wheel_sha256": whl_sha,
                "verified_wheel_path": str(whl_path),
            },
        ),
        patch.object(upgrade_github_cell, "_pip_install_from_github", return_value=(True, "installed")),
        patch.object(upgrade_github_cell, "find_plugin_root", return_value=live_dir),
        patch.object(upgrade_github_cell, "get_plugin_version", return_value="1.2.3"),
        patch.object(
            upgrade_github_cell,
            "_refresh_plugin_install",
            return_value={"status": "unchanged", "changed": False, "install_mode_after": "editable", "reason": "ok"},
        ),
        patch.object(upgrade_github_cell, "_sync_wheel_across_other_pythons", return_value={"ok": True, "skipped": True}),
        patch.object(
            upgrade_github_cell,
            "_refresh_native_binary_from_release",
            return_value={"ok": True, "skipped": True, "hard_fail": False},
        ),
        patch.object(upgrade_github_cell, "_try_load_migrations_module", return_value=None),
        patch.object(upgrade_github_cell, "_sync_repo_lockfile", return_value=(repo_dir / ".ops" / "fractalpus.lock.json", True)),
        patch.object(upgrade_github_cell, "_run_doctor_subprocess", return_value={"ok": True, "checks": []}),
        patch("fractalpus.hook_isolation_canary.run_hook_isolation_canary", return_value={"ok": False, "error": "canary_boom"}),
        patch(
            "fractalpus.commands.cli_cells.upgrade_github_cell.subprocess.run",
            return_value=subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        ),
    ):
        rc_b = upgrade_github_cell._cmd_upgrade_from_github(_make_gh_args(repo_dir), plugins_dir=plugins_dir)

    out_b = json.loads(capsys.readouterr().out)
    assert rc_b == 1
    assert out_b["ok"] is False
    assert out_b["canary_ok"] is False
    assert out_b["rolled_back"] is True


# ---------------------------------------------------------------------------
# 2. Isolated -I -B parity.split_brain (_probe_python_fractalpus_versions)
# ---------------------------------------------------------------------------


def test_probe_python_fractalpus_versions_uses_isolated_tempdir_and_empty_pythonpath(tmp_path: Path) -> None:
    secondary = tmp_path / "secondary_python.exe"
    secondary.write_text("", encoding="utf-8")
    captured_probes: list[dict[str, Any]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] in ("where.exe", "which"):
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{sys.executable}\n{secondary}\n", stderr="")
        captured_probes.append({"cmd": cmd, "cwd": kwargs.get("cwd"), "env": kwargs.get("env") or {}})
        ver = "9.9.9" if cmd[0] == os.path.abspath(str(sys.executable)) else "1.0.0"
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{ver}\n", stderr="")

    with patch.object(native_blood.subprocess, "run", side_effect=_fake_run):
        rows = native_blood._probe_python_fractalpus_versions()

    assert len(rows) == 2
    assert len(captured_probes) == 2
    expected_cwd = tempfile.gettempdir()
    for probe in captured_probes:
        assert probe["cmd"][1:4] == ["-I", "-B", "-c"]
        assert probe["cwd"] == expected_cwd
        assert probe["env"].get("PYTHONPATH") == ""

    versions = {r["version"] for r in rows}
    assert versions == {"9.9.9", "1.0.0"}


# ---------------------------------------------------------------------------
# 3. local_self_upgrade._run_git timeout and 1 retry
# ---------------------------------------------------------------------------


def test_run_git_defaults_to_60s_and_retries_once_on_timeout(tmp_path: Path) -> None:
    timeouts: list[float] = []
    calls = 0

    def _flaky_git(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        timeouts.append(kwargs["timeout"])
        if calls == 1:
            raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])
        return subprocess.CompletedProcess(args[0], 0, stdout="ok\n", stderr="")

    with patch("fractalpus.local_self_upgrade.subprocess.run", side_effect=_flaky_git):
        res = _run_git(tmp_path, "status")

    assert res.returncode == 0
    assert calls == 2
    assert timeouts == [60.0, 60.0]

    always_calls = 0

    def _always_timeout(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal always_calls
        always_calls += 1
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])

    with (
        patch("fractalpus.local_self_upgrade.subprocess.run", side_effect=_always_timeout),
        pytest.raises(subprocess.TimeoutExpired),
    ):
        _run_git(tmp_path, "status")

    assert always_calls == 2


# ---------------------------------------------------------------------------
# 4. plugin_recovery out-of-dir slots and exact-PID shadow recycling
# ---------------------------------------------------------------------------


def test_plugin_recovery_slots_live_strictly_outside_plugins_dir(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    live = plugins_dir / "fractalpus"

    st = staging_path(live, token="abc123")
    bk = backup_path(live)
    qt = _quarantine_path(live)

    resolved_plugins = plugins_dir.resolve()
    for p in (st, bk, qt):
        assert not p.resolve().is_relative_to(resolved_plugins), f"{p} must be outside {resolved_plugins}"


def test_evict_shadow_plugin_dirs_recycles_only_exact_bound_shadow_pids(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    live = plugins_dir / "fractalpus"
    live.mkdir()
    shadow = plugins_dir / ".fractalpus.backup.20260101"
    shadow.mkdir()
    (shadow / "marker.txt").write_text("shadow", encoding="utf-8")

    killed_pids: list[int] = []
    shadow_pid = 999991
    unrelated_pid = 999992

    def _fake_lister() -> list[dict[str, object]]:
        return [
            {"pid": os.getpid(), "name": "python.exe", "cmdline": f"python {shadow}/hook.py"},
            {"pid": os.getppid(), "name": "python.exe", "cmdline": f"python {shadow}/parent.py"},
            {"pid": unrelated_pid, "name": "python.exe", "cmdline": "python unrelated_app.py"},
            {"pid": shadow_pid, "name": "python.exe", "cmdline": f"python {shadow}/mcp_server.py"},
        ]

    def _fake_killer(pid: int) -> bool:
        killed_pids.append(pid)
        return True

    real_replace = os.replace
    attempts = 0

    def _locked_once_replace(src: Any, dst: Any) -> None:
        nonlocal attempts
        if Path(src) == shadow and attempts == 0:
            attempts += 1
            err = OSError("locked by shadow mcp")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        real_replace(src, dst)

    with (
        patch("fractalpus.plugin_recovery.os.replace", side_effect=_locked_once_replace),
        patch("fractalpus.plugin_recovery.Path.rename", side_effect=OSError("locked")),
        patch("fractalpus.plugin_recovery.shutil.move", side_effect=OSError("locked")),
    ):
        evicted = evict_shadow_plugin_dirs(
            plugins_dir,
            process_lister=_fake_lister,
            process_killer=_fake_killer,
        )

    assert len(evicted) == 1
    assert not shadow.exists()
    assert killed_pids == [shadow_pid]
    assert os.getpid() not in killed_pids
    assert os.getppid() not in killed_pids
    assert unrelated_pid not in killed_pids


# ---------------------------------------------------------------------------
# 5. Clean site-packages imports (zero `scripts.*` imports)
# ---------------------------------------------------------------------------


def test_five_modified_modules_have_zero_scripts_imports() -> None:
    offenders: list[str] = []
    for mod_path in _FIVE_MODIFIED_MODULES:
        tree = ast.parse(mod_path.read_text(encoding="utf-8"), filename=str(mod_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and (
                node.module == "scripts" or node.module.startswith("scripts.")
            ):
                offenders.append(f"{mod_path.name}:{node.lineno}: from {node.module} import ...")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "scripts" or alias.name.startswith("scripts."):
                        offenders.append(f"{mod_path.name}:{node.lineno}: import {alias.name}")
    assert offenders == []
