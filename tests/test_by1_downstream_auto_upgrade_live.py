"""Behavioral tests for BY-1 (#8290): unstarve autopilot hub & downstream auto-upgrade."""

from __future__ import annotations

import importlib.util
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.multi_repo_hub import MultiRepoAutopilotHub, enroll_repo
from fractalpus.autopilot.native_hub_bridge import (
    PYTHON_FALLBACK_ENGINE,
    select_hub_daemon_engine,
)
from fractalpus.commands.cli_cells import _install_helpers
from fractalpus.upgrade_cells.downstream_auto_upgrade import (
    _is_ephemeral_temp_fp_dir,
    prune_stale_repos_registry,
)


def _load_session_auto_upgrade_module() -> Any:
    mod_path = Path(__file__).resolve().parents[1] / "hooks" / "guards" / "session_auto_upgrade.py"
    spec = importlib.util.spec_from_file_location("session_auto_upgrade_by1", mod_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_autopilot_hub_ticks_python_subsystems(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Default hub selection chooses Python MultiRepoAutopilotHub and persists ticks >= 1."""
    monkeypatch.delenv("FRACTALPUS_AUTOPILOT_PYTHON_HUB", raising=False)
    selection = select_hub_daemon_engine()
    assert selection["engine"] == PYTHON_FALLBACK_ENGINE
    assert selection["used_native"] is False

    repo_dir = tmp_path / "repo"
    (repo_dir / ".ops").mkdir(parents=True)
    state_path = tmp_path / "hub" / "autopilot_hub.json"
    enroll_repo(repo_dir, state_path=state_path, interval=0.05, dry_run=True)

    hub = MultiRepoAutopilotHub(
        state_path=state_path,
        poll_interval=0.05,
        tick_fn=lambda _r, _e: {"status": "running", "last_errors": []},
        enable_rsi_flywheel=False,
        enable_cross_repo_smartscript_sync=False,
    )
    assert hub.repo_tick_timeout >= 240.0
    receipts = hub.run_once()
    assert len(receipts) == 1
    assert receipts[0]["tick_count"] >= 1

    saved = json.loads(state_path.read_text(encoding="utf-8"))
    entries = list(saved["repos"].values())
    assert len(entries) == 1
    assert entries[0]["tick_count"] >= 1


def test_session_auto_upgrade_reads_xdg_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """session_auto_upgrade reads canonical XDG ~/.config/fractalpus/config.json."""
    mod = _load_session_auto_upgrade_module()
    xdg_dir = tmp_path / "xdg"
    cfg_file = xdg_dir / "fractalpus" / "config.json"
    cfg_file.parent.mkdir(parents=True)
    cfg_file.write_text(
        json.dumps({"auto_upgrade": {"enabled": True, "check_interval_minutes": 10}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))

    cfg = mod._load_auto_upgrade_cfg(tmp_path / "no_repo")
    assert cfg["enabled"] is True
    assert cfg["check_interval_minutes"] == 10


def test_prune_stale_repos_registry_removes_temp_fp_dirs(tmp_path: Path) -> None:
    """prune_stale_repos_registry atomically removes dead and Temp/fp_* ephemeral dirs."""
    live_repo = tmp_path / "real_repo"
    live_repo.mkdir()
    missing_repo = tmp_path / "missing_repo"

    fp_dir = Path(tempfile.mkdtemp(prefix="fp_by1_test_"))
    try:
        assert _is_ephemeral_temp_fp_dir(fp_dir) is True
        assert _is_ephemeral_temp_fp_dir(live_repo) is False

        registry_path = tmp_path / "repos.json"
        registry_path.write_text(
            json.dumps(
                {
                    "repos": [
                        {"path": str(live_repo)},
                        {"path": str(missing_repo)},
                        {"path": str(fp_dir)},
                    ]
                }
            ),
            encoding="utf-8",
        )
        res = prune_stale_repos_registry(registry_path)
        assert res["ok"] is True
        assert res["pruned"] == 2
        assert res["kept"] == 1

        updated = json.loads(registry_path.read_text(encoding="utf-8"))
        assert updated["repos"] == [{"path": str(live_repo)}]
    finally:
        if fp_dir.exists():
            fp_dir.rmdir()


def test_install_helpers_handles_winerror_145_rename_aside(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_is_win_sharing_error recognizes WinError 145 and _install_plugin_target renames aside."""
    err_145 = OSError("directory not empty")
    err_145.winerror = 145  # type: ignore[attr-defined]
    assert _install_helpers._is_win_sharing_error(err_145) is True

    src = tmp_path / "src_plugin"
    src.mkdir()
    (src / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "1.0.0"}), encoding="utf-8")

    plugins_parent = tmp_path / "plugins"
    dst = plugins_parent / "fractalpus"
    dst.mkdir(parents=True)
    (dst / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "0.9.0"}), encoding="utf-8")

    def _fail_145(*_args: Any, **_kwargs: Any) -> None:
        exc = OSError("directory not empty")
        exc.winerror = 145  # type: ignore[attr-defined]
        raise exc

    monkeypatch.setattr(shutil, "rmtree", _fail_145)
    ok, actual_mode, _msg = _install_helpers._install_plugin_target(src, dst, "copy", force=True)
    assert ok is True
    assert actual_mode == "copy"
    state_dir = plugins_parent.parent / ".fractalpus-plugin-state"
    renamed_old = list(state_dir.glob("backup-fractalpus-*.old.*"))
    assert len(renamed_old) >= 1
