"""Real-behavior regression tests for Astra Round-2 Bucket 1 (#4599, B1-05..10)."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
import types
import zipfile
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands.cli_cells import _upgrade_github_helpers as gh_helpers
from fractalpus.commands.cli_cells import upgrade_github_cell as gh_cell
from fractalpus.upgrade_cells import canary_rollback as cr
from fractalpus.upgrade_cells import downstream_auto_upgrade as dau

# ---------------------------------------------------------------------------
# B1-05: Duplicate / conflicting SHA256SUMS.txt entries must fail closed
# ---------------------------------------------------------------------------


def test_b1_05_duplicate_and_conflicting_sha256sums_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whl_bytes = b"wheel-content-v1"
    good_hex = hashlib.sha256(whl_bytes).hexdigest()
    bad_hex = "a" * 64

    # 1. parse_sha256sums rejects duplicate conflicting entries (both orders)
    with pytest.raises(ValueError, match="duplicate_sha256sums_entry"):
        cr.parse_sha256sums(f"{bad_hex}  fractalpus-1.0.0-py3-none-any.whl\n{good_hex}  fractalpus-1.0.0-py3-none-any.whl\n")

    with pytest.raises(ValueError, match="duplicate_sha256sums_entry"):
        cr.parse_sha256sums(f"{good_hex}  fractalpus-1.0.0-py3-none-any.whl\n{good_hex}  fractalpus-1.0.0-py3-none-any.whl\n")

    # 2. parse_sha256sums rejects ambiguous basenames with conflicting digests
    with pytest.raises(ValueError, match="ambiguous_sha256sums_basename"):
        cr.parse_sha256sums(f"{bad_hex}  dir1/fractalpus-1.0.0-py3-none-any.whl\n{good_hex}  dir2/fractalpus-1.0.0-py3-none-any.whl\n")

    # 3. verify_release_artifacts fails closed on duplicate entries even when good digest is last
    whl_path = tmp_path / "fractalpus-1.0.0-py3-none-any.whl"
    whl_path.write_bytes(whl_bytes)
    dup_sums = f"{bad_hex}  {whl_path.name}\n{good_hex}  {whl_path.name}\n"
    res = cr.verify_release_artifacts([whl_path], dup_sums)
    assert res["ok"] is False
    assert res["sha256_mismatch"] is True
    assert "duplicate_sha256sums_entry" in res["error"]

    # 4. verify_all_release_assets_sha256 fails closed on duplicate entries
    class _FakeResp(io.BytesIO):
        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _fake_urlopen(req: Any, timeout: float = 15.0) -> _FakeResp:
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "SHA256SUMS.txt" in url:
            return _FakeResp(dup_sums.encode("utf-8"))
        return _FakeResp(whl_bytes)

    fake_urllib = types.SimpleNamespace(
        request=types.SimpleNamespace(Request=lambda url, headers=None: types.SimpleNamespace(full_url=url), urlopen=_fake_urlopen),
        error=types.SimpleNamespace(URLError=OSError, HTTPError=OSError),
    )
    monkeypatch.setattr(gh_helpers, "_cli_attr", lambda name, default=None: fake_urllib if name == "urllib" else default)

    release_data = {
        "assets": [
            {"name": "SHA256SUMS.txt", "browser_download_url": "https://example.test/SHA256SUMS.txt"},
            {"name": whl_path.name, "browser_download_url": f"https://example.test/{whl_path.name}"},
        ]
    }
    all_res = gh_helpers.verify_all_release_assets_sha256(release_data)
    assert all_res["ok"] is False
    assert all_res["sha256_mismatch"] is True
    assert "duplicate_sha256sums_entry" in all_res["error"]


# ---------------------------------------------------------------------------
# B1-06: Non-hex digest rejected + SHA-256 verified BEFORE wheel extraction
# ---------------------------------------------------------------------------


def test_b1_06_non_hex_digest_rejected_and_canary_verifies_sha256_before_extract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. 64 non-hex chars must NOT pass _release_has_sha256_asset
    non_hex_body = {
        "assets": [
            {"name": "fractalpus-1.0.0-py3-none-any.whl", "digest": "sha256:" + ("z" * 64)},
        ]
    }
    assert dau._release_has_sha256_asset(non_hex_body) is False

    valid_hex_body = {
        "assets": [
            {"name": "fractalpus-1.0.0-py3-none-any.whl", "digest": "sha256:" + ("a1b2c3d4" * 8)},
        ]
    }
    assert dau._release_has_sha256_asset(valid_hex_body) is True

    # 2. verify_staged_wheel_canary verifies SHA-256 BEFORE opening ZipFile
    whl = tmp_path / "fractalpus-1.0.0-py3-none-any.whl"
    with zipfile.ZipFile(whl, "w") as zf:
        zf.writestr("fractalpus/__init__.py", "__version__ = '9.9.9'\n")

    zip_opened = False
    orig_zip = zipfile.ZipFile

    def _spy_zip(*args: Any, **kwargs: Any) -> Any:
        nonlocal zip_opened
        zip_opened = True
        return orig_zip(*args, **kwargs)

    monkeypatch.setattr(dau.zipfile, "ZipFile", _spy_zip)

    res = dau.verify_staged_wheel_canary(whl, expected_sha256="0" * 64)
    assert res["ok"] is False
    assert res["canary_ok"] is False
    assert res["sha256_mismatch"] is True
    assert zip_opened is False

    # 3. run_downstream_auto_upgrade fails closed BEFORE pre_swap_canary on mismatch
    canary_called = False

    def _spy_canary() -> dict[str, Any]:
        nonlocal canary_called
        canary_called = True
        return {"ok": True, "canary_ok": True}

    repo = tmp_path / "downstream_repo"
    repo.mkdir()
    (repo / ".ops").mkdir()
    (repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"auto_upgrade": {"enabled": True, "verify_canary": True}}),
        encoding="utf-8",
    )

    rcpt = dau.run_downstream_auto_upgrade(
        repo_root=repo,
        force=True,
        state_dir=tmp_path / "state",
        installed_version="1.0.0",
        fetch_fn=lambda **kw: {
            "ok": True,
            "not_modified": False,
            "tag": "v1.1.0",
            "version": "1.1.0",
            "wheel_sha256_verified": True,
            "wheel_sha256": "0" * 64,
        },
        pre_swap_canary=_spy_canary,
        staged_wheel_path=whl,
    )
    assert rcpt["status"] == "failed"
    assert rcpt["sha256_mismatch"] is True
    assert canary_called is False


# ---------------------------------------------------------------------------
# B1-07 & B1-08: Rollback removes newly created plugin, restores pip, and
# propagates PermissionError on lockfile restore honestly
# ---------------------------------------------------------------------------


def _run_upgrade_cell_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_lock_replace: bool = False,
) -> tuple[int, dict[str, Any], list[str], Path]:
    repo_dir = tmp_path / "repo"
    (repo_dir / ".ops").mkdir(parents=True)
    lock_path = repo_dir / ".ops" / "fractalpus.lock.json"
    lock_path.write_text(json.dumps({"version": "1.0.0", "commit_sha": "oldsha"}), encoding="utf-8")

    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    # Plugin dir intentionally does NOT exist before upgrade (B1-07)
    target_plugin_dir = plugins_dir / "fractalpus"

    whl_path = tmp_path / "fractalpus-1.1.0-py3-none-any.whl"
    whl_bytes = b"fake-wheel-bytes"
    whl_path.write_bytes(whl_bytes)
    whl_sha = hashlib.sha256(whl_bytes).hexdigest()

    pip_calls: list[str] = []

    def _fake_pip_install(spec: str, **kwargs: Any) -> tuple[bool, str]:
        pip_calls.append(spec)
        return True, "Successfully installed"

    def _fake_refresh(*, plugin_root: Path, plugins_dir: Path, mode: str, dry_run: bool) -> dict[str, Any]:
        # Simulate refresh deploying the real plugin dir
        target_plugin_dir.mkdir(parents=True, exist_ok=True)
        (target_plugin_dir / "marker.txt").write_text("v1.1.0", encoding="utf-8")
        return {"status": "installed"}

    def _fake_sync_lock(repo: Path, plugin_root: Path, extra_fields: dict[str, Any] | None = None) -> tuple[Path, bool]:
        lock_path.write_text(json.dumps({"version": "1.1.0", "commit_sha": "newsha"}), encoding="utf-8")
        return lock_path, True

    def _fake_doctor(*, repo_dir: Path, plugins_dir: Path) -> dict[str, Any]:
        # Fail canary to trigger rollback
        return {"ok": False, "checks": [{"name": "doctor", "ok": False}]}

    def _fake_resolve_wheel(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "package_spec": str(whl_path),
            "verified_wheel_path": str(whl_path),
            "wheel_sha256": whl_sha,
            "wheel_sha256_verified": True,
            "require_hashes_file": "",
            "install_source": "release_wheel",
            "temp_dir": None,
        }

    # Provide a valid fake plugin root with version
    fake_root = tmp_path / "pkg_root"
    fake_root.mkdir()
    ver_calls = {"n": 0}

    def _fake_get_ver(_root: Path | None = None) -> str:
        ver_calls["n"] += 1
        return "1.0.0" if ver_calls["n"] == 1 else "1.1.0"

    attr_map: dict[str, Any] = {
        "_pip_install_from_github": _fake_pip_install,
        "_resolve_github_ref": lambda repo, ref: {"ok": True, "commit_sha": "newsha"},
        "_resolve_verified_release_wheel_spec": _fake_resolve_wheel,
        "_extract_resolved_commit_sha": lambda detail: "newsha",
        "_format_win_pip_lock_hint": lambda detail: "",
        "find_plugin_root": lambda: fake_root,
        "get_plugin_version": _fake_get_ver,
        "_try_load_migrations_module": lambda: None,
        "_resolve_upgrade_mode": lambda mode, **kw: "copy",
        "_refresh_plugin_install": _fake_refresh,
        "_sync_repo_lockfile": _fake_sync_lock,
        "_migration_report_has_error": lambda r: False,
        "_run_doctor_subprocess": _fake_doctor,
    }
    monkeypatch.setattr(gh_cell, "_cli_attr", lambda name, default=None: attr_map.get(name, default))

    if fail_lock_replace:
        orig_replace = os.replace

        def _failing_replace(src: str, dst: str) -> None:
            if str(dst) == str(lock_path):
                raise PermissionError("lockfile locked by another process")
            orig_replace(src, dst)

        monkeypatch.setattr(gh_cell.os, "replace", _failing_replace)

    args = argparse.Namespace(
        repo=str(repo_dir),
        plugins_dir=str(plugins_dir),
        github_repo="josh-p-dev/Fractalpus",
        ref="v1.1.0",
        mode="copy",
        dry_run=False,
        json=True,
        force=True,
        migrate_legacy=False,
        all_repos=False,
        allow_unverified_source=False,
        auto_upgrade=False,
    )
    rc = gh_cell._cmd_upgrade_from_github(args, plugins_dir=plugins_dir)
    tx_state = json.loads((repo_dir / ".ops" / "auto_upgrade_tx.json").read_text(encoding="utf-8"))
    return rc, tx_state, pip_calls, target_plugin_dir


def test_b1_07_rollback_removes_newly_deployed_plugin_and_restores_prior_pip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rc, tx_state, pip_calls, target_plugin_dir = _run_upgrade_cell_harness(
        tmp_path, monkeypatch, fail_lock_replace=False
    )
    assert rc != 0
    assert tx_state["plugin_existed"] is False
    assert tx_state["rollback_ok"] is True
    assert tx_state["lock_restored"] is True
    assert not target_plugin_dir.exists(), "Newly deployed plugin dir must be removed on rollback"
    assert any(c == "fractalpus==1.0.0" for c in pip_calls), f"Expected pip rollback call, got {pip_calls}"


def test_b1_08_lockfile_permission_error_not_swallowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rc, tx_state, _pip_calls, _target_plugin_dir = _run_upgrade_cell_harness(
        tmp_path, monkeypatch, fail_lock_replace=True
    )
    assert rc != 0
    assert tx_state["lock_restored"] is False
    assert tx_state["rollback_ok"] is False
    assert tx_state["status"] == "rollback_failed"
    assert any("lockfile_restore_failed:PermissionError" in e for e in tx_state["rollback_errors"])


# ---------------------------------------------------------------------------
# B1-09: Failed compensating rename preserves recovery state and journals
# ---------------------------------------------------------------------------


def test_b1_09_failed_compensating_rename_preserves_recovery_and_journals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live = tmp_path / "live_plugin"
    live.mkdir()
    (live / "current.txt").write_text("live", encoding="utf-8")

    backup = tmp_path / "backup_plugin"
    backup.mkdir()
    (backup / "old.txt").write_text("backup", encoding="utf-8")

    orig_replace = os.replace
    call_idx = {"n": 0}

    def _sim_windows_lock(src: str, dst: str) -> None:
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            # First rename: live -> tmp_old succeeds
            orig_replace(src, dst)
            return
        # Both tmp_new -> live AND compensating tmp_old -> live fail
        raise PermissionError("WinError 32 sharing violation")

    monkeypatch.setattr(cr.os, "replace", _sim_windows_lock)

    res = cr.restore_install_backup(backup, live)
    assert res["ok"] is False
    assert res["live_dir_missing"] is True
    assert "compensation" in res["error"]
    assert Path(res["displaced_live_path"]).is_dir()
    assert Path(res["backup_preserved_path"]).is_dir()
    journal = Path(res["recovery_journal_path"])
    assert journal.is_file()
    journal_data = json.loads(journal.read_text(encoding="utf-8"))
    assert journal_data["live_dir_missing"] is True
    assert "PermissionError" in journal_data["compensation_error"]


# ---------------------------------------------------------------------------
# B1-10: Canary runs isolated fresh subprocesses rather than cached modules
# ---------------------------------------------------------------------------


def test_b1_10_canary_runs_isolated_fresh_subprocesses_not_cached_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Create a broken candidate installation on disk where mcp_server has a syntax error
    broken_root = tmp_path / "broken_pkg"
    (broken_root / "fractalpus").mkdir(parents=True)
    (broken_root / "fractalpus" / "__init__.py").write_text("__version__ = '1.2.3'\n", encoding="utf-8")
    (broken_root / "fractalpus" / "mcp_server.py").write_text("def broken(:\n", encoding="utf-8")
    (broken_root / "fractalpus" / "bus.py").write_text("OK = True\n", encoding="utf-8")

    # Even if fractalpus.mcp_server is validly cached in-process, the canary must fail!
    monkeypatch.setitem(sys.modules, "fractalpus.mcp_server", types.ModuleType("fractalpus.mcp_server"))

    repo_dir = tmp_path / "repo"
    (repo_dir / ".ops").mkdir(parents=True)
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()

    whl_path = tmp_path / "fractalpus-1.2.3-py3-none-any.whl"
    whl_bytes = b"fake-wheel-123"
    whl_path.write_bytes(whl_bytes)
    whl_sha = hashlib.sha256(whl_bytes).hexdigest()

    attr_map: dict[str, Any] = {
        "_pip_install_from_github": lambda spec, **kw: (True, "ok"),
        "_resolve_github_ref": lambda repo, ref: {"ok": True, "commit_sha": "sha123"},
        "_resolve_verified_release_wheel_spec": lambda *a, **kw: {
            "ok": True,
            "package_spec": str(whl_path),
            "verified_wheel_path": str(whl_path),
            "wheel_sha256": whl_sha,
            "wheel_sha256_verified": True,
            "require_hashes_file": "",
            "install_source": "release_wheel",
            "temp_dir": None,
        },
        "_extract_resolved_commit_sha": lambda detail: "sha123",
        "_format_win_pip_lock_hint": lambda detail: "",
        "find_plugin_root": lambda: broken_root,
        "get_plugin_version": lambda _r=None: "1.2.3",
        "_try_load_migrations_module": lambda: None,
        "_resolve_upgrade_mode": lambda mode, **kw: "copy",
        "_refresh_plugin_install": lambda **kw: {"status": "installed"},
        "_sync_repo_lockfile": lambda repo, root, extra_fields=None: (repo / ".ops" / "fractalpus.lock.json", True),
        "_migration_report_has_error": lambda r: False,
        "_run_doctor_subprocess": lambda **kw: {"ok": True, "checks": []},
    }
    monkeypatch.setattr(gh_cell, "_cli_attr", lambda name, default=None: attr_map.get(name, default))

    args = argparse.Namespace(
        repo=str(repo_dir),
        plugins_dir=str(plugins_dir),
        github_repo="josh-p-dev/Fractalpus",
        ref="v1.2.3",
        mode="copy",
        dry_run=False,
        json=True,
        force=True,
        migrate_legacy=False,
        all_repos=False,
        allow_unverified_source=False,
        auto_upgrade=False,
    )
    rc = gh_cell._cmd_upgrade_from_github(args, plugins_dir=plugins_dir)
    tx_state = json.loads((repo_dir / ".ops" / "auto_upgrade_tx.json").read_text(encoding="utf-8"))
    assert rc != 0
    assert tx_state["canary_ok"] is False
    assert tx_state["canary_score"] != "5/5"
