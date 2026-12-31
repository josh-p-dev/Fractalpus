"""Tests for ops tmp offload and worktree scan skip helpers."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from fractalpus.commands import _shared as cmd_shared
from fractalpus.doctor_cells import _common as doctor_common


def test_reexports_in_commands_shared() -> None:
    assert cmd_shared.DEFAULT_TMP_ENV_VAR == doctor_common.DEFAULT_TMP_ENV_VAR
    assert cmd_shared.SKIP_DIR_NAMES == doctor_common.SKIP_DIR_NAMES
    assert cmd_shared.resolve_ops_tmp_dir is doctor_common.resolve_ops_tmp_dir
    assert cmd_shared.should_skip_scan_path is doctor_common.should_skip_scan_path
    assert cmd_shared.iter_repo_files is doctor_common.iter_repo_files


def test_resolve_ops_tmp_dir_env_override(monkeypatch, tmp_path: Path) -> None:
    target = tmp_path / "custom-env-tmp"
    monkeypatch.setenv(doctor_common.DEFAULT_TMP_ENV_VAR, str(target))

    resolved = doctor_common.resolve_ops_tmp_dir(tmp_path, ensure=False)
    assert resolved == target
    assert not target.exists()

    ensured = doctor_common.resolve_ops_tmp_dir(tmp_path, ensure=True)
    assert ensured == target
    assert target.is_dir()


def test_resolve_ops_tmp_dir_config_override(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv(doctor_common.DEFAULT_TMP_ENV_VAR, raising=False)
    cfg_target = tmp_path / "cfg-tmp"
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"tmp_dir": str(cfg_target)}),
        encoding="utf-8",
    )

    assert doctor_common.resolve_ops_tmp_dir(tmp_path) == cfg_target

    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"ops_tmp_dir": str(tmp_path / "ops-cfg-tmp")}),
        encoding="utf-8",
    )
    # Clear per-run cache by ensuring fresh path check via uncached repo root or direct _cache_delete
    doctor_common._cache_delete(f"read_json:{ops_dir / 'fractalpus.json'}")
    assert doctor_common.resolve_ops_tmp_dir(tmp_path) == tmp_path / "ops-cfg-tmp"


def test_resolve_ops_tmp_dir_repo_default_and_system_fallback(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(doctor_common.DEFAULT_TMP_ENV_VAR, raising=False)

    assert doctor_common.resolve_ops_tmp_dir(tmp_path) == tmp_path / ".ops" / "tmp"
    assert doctor_common.resolve_ops_tmp_dir(None) == (
        Path(tempfile.gettempdir()) / "fractalpus-tmp"
    )


def test_disk_cache_offload_save_and_load(monkeypatch, tmp_path: Path) -> None:
    offload = tmp_path / "offloaded-cache"
    monkeypatch.setenv(doctor_common.DEFAULT_TMP_ENV_VAR, str(offload))

    cache_path = doctor_common._disk_cache_path("sample/key", repo_root=tmp_path)
    assert cache_path.parent == offload
    assert cache_path.name == "fractalpus-doctor-cache-sample_key.json"

    doctor_common._save_disk_cache("sample/key", {"ok": True}, repo_root=tmp_path)
    assert cache_path.is_file()
    assert doctor_common._load_disk_cache("sample/key", repo_root=tmp_path) == {"ok": True}


def test_should_skip_scan_path() -> None:
    assert doctor_common.should_skip_scan_path(Path("repo/.git/HEAD"))
    assert doctor_common.should_skip_scan_path(Path("repo/__pycache__/mod.pyc"))
    assert doctor_common.should_skip_scan_path(Path("repo/node_modules/pkg/index.js"))
    assert doctor_common.should_skip_scan_path(Path("repo/.ops/worktrees/wt1/file.py"))
    assert doctor_common.should_skip_scan_path(Path("repo/worktrees/wt2/file.py"))
    assert not doctor_common.should_skip_scan_path(Path("repo/src/app.py"))
    assert not doctor_common.should_skip_scan_path(Path("repo/.ops/CURRENT.md"))


def test_iter_repo_files_skips_ignored_dirs(tmp_path: Path) -> None:
    keep_files = [
        tmp_path / "README.md",
        tmp_path / "src" / "main.py",
        tmp_path / ".ops" / "CURRENT.md",
    ]
    skip_files = [
        tmp_path / ".git" / "config",
        tmp_path / "src" / "__pycache__" / "main.cpython-311.pyc",
        tmp_path / "web" / "node_modules" / "dep" / "index.js",
        tmp_path / ".ops" / "worktrees" / "wt1" / "stale.py",
        tmp_path / "worktrees" / "wt2" / "stale.py",
    ]
    for path in keep_files + skip_files:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")

    found = sorted(p.relative_to(tmp_path).as_posix() for p in doctor_common.iter_repo_files(tmp_path))
    expected = sorted(p.relative_to(tmp_path).as_posix() for p in keep_files)
    assert found == expected
