"""Regression tests for AL-2 #8003: census site-packages guard & bounded walks."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from fractalpus.architect import contention_radar
from fractalpus.auditor_cells import (
    determinism_collapse_auditor,
    philosophy_violation_auditor,
)
from fractalpus.auditor_cells.lifecycle_consumption import auditor as lifecycle_auditor
from fractalpus.octopus_ledger import census


def test_census_is_package_install_path() -> None:
    assert census._is_package_install_path(Path("pkg") / "site-packages" / "fractalpus")
    assert census._is_package_install_path(Path("pkg") / "dist-packages" / "fractalpus")
    assert not census._is_package_install_path(Path("workspace") / "my_repo")


def test_census_resolve_default_root_avoids_site_packages(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_REPO_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    fake_module = tmp_path / "env" / "lib" / "site-packages" / "fractalpus" / "octopus_ledger" / "census.py"
    with patch.object(census, "__file__", str(fake_module)):
        resolved = census._resolve_default_repo_root()
    assert resolved == tmp_path.resolve()
    assert not census._is_package_install_path(resolved)


def test_census_resolve_default_root_respects_env(tmp_path: Path, monkeypatch) -> None:
    custom = tmp_path / "custom_repo"
    custom.mkdir()
    monkeypatch.setenv("FRACTALPUS_REPO_ROOT", str(custom))
    assert census._resolve_default_repo_root() == custom.resolve()


def test_census_refuses_to_write_backlog_into_site_packages(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "fractalpus").mkdir()
    (repo / "fractalpus" / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    fake_ops = tmp_path / "env" / "site-packages" / ".ops"
    fake_ops.mkdir(parents=True)

    result = census.run_organ_census(
        repo_root=repo,
        ops_dir=fake_ops,
        persist_backlog=True,
    )
    assert "integration_backlog_path" not in result
    assert not (fake_ops / "integration_backlog.json").exists()


def test_contention_radar_skips_worktrees() -> None:
    assert ".worktrees" in contention_radar.SKIP_DIRS
    assert "worktrees" in contention_radar.SKIP_DIRS


def test_determinism_collapse_walk_files_prunes_worktrees(tmp_path: Path) -> None:
    assert ".worktrees" in determinism_collapse_auditor._SKIP_DIRS
    assert "worktrees" in determinism_collapse_auditor._SKIP_DIRS

    (tmp_path / "real.py").write_text("x = 1\n", encoding="utf-8")
    wt = tmp_path / ".worktrees" / "lane_a"
    wt.mkdir(parents=True)
    (wt / "dup.py").write_text("x = 2\n", encoding="utf-8")
    wt2 = tmp_path / "worktrees" / "lane_b"
    wt2.mkdir(parents=True)
    (wt2 / "dup2.py").write_text("x = 3\n", encoding="utf-8")

    found = determinism_collapse_auditor._walk_files(tmp_path, suffix=".py")
    rels = [p.relative_to(tmp_path).as_posix() for p in found]
    assert rels == ["real.py"]


def test_philosophy_auditor_iter_python_files_prunes_worktrees(tmp_path: Path) -> None:
    assert ".worktrees" in philosophy_violation_auditor._SKIP_DIRS
    assert "worktrees" in philosophy_violation_auditor._SKIP_DIRS

    src = tmp_path / "fractalpus"
    src.mkdir()
    (src / "mod.py").write_text("x = 1\n", encoding="utf-8")
    wt = src / ".worktrees" / "lane_a"
    wt.mkdir(parents=True)
    (wt / "dup.py").write_text("x = 2\n", encoding="utf-8")

    found = philosophy_violation_auditor._iter_python_files(tmp_path)
    rels = [p.relative_to(tmp_path).as_posix() for p in found]
    assert rels == ["fractalpus/mod.py"]


def test_lifecycle_auditor_prunes_worktrees(tmp_path: Path) -> None:
    assert ".worktrees" in lifecycle_auditor._SKIP_DIRS
    assert "worktrees" in lifecycle_auditor._SKIP_DIRS

    src = tmp_path / "fractalpus"
    src.mkdir()
    (src / "real_mod.py").write_text("def hello() -> int:\n    return 1\n", encoding="utf-8")
    wt = src / ".worktrees" / "lane_a"
    wt.mkdir(parents=True)
    (wt / "dup_mod.py").write_text("def ghost() -> int:\n    return 2\n", encoding="utf-8")

    report = lifecycle_auditor.scan_lifecycle_consumption(tmp_path)
    all_paths = [entry.rel_path for entry in report.records]
    assert not any(".worktrees" in p or "worktrees" in p for p in all_paths)
