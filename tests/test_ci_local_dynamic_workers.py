"""Behavioral tests for dynamic pytest worker governor, .ops/ exclusion, and 10->20 sniper migration."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus import ci_local

_MIGRATIONS_PATH = Path(__file__).resolve().parent.parent / "scripts" / "migrations.py"


def _load_migrations():
    spec = importlib.util.spec_from_file_location("fractalpus_scripts_migrations", _MIGRATIONS_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


migrations = _load_migrations()


def _fake_worktree_porcelain(count: int) -> str:
    return "\n".join(
        f"worktree /tmp/wt-{i}\nHEAD 0123456789abcdef0123456789abcdef01234567\nbranch refs/heads/wt-{i}\n"
        for i in range(count)
    )


@pytest.mark.parametrize(
    ("cpu_count", "worktrees", "expected"),
    [
        (16, 1, 16),
        (16, 8, 2),
        (16, 32, 2),
        (64, 1, 64),
        (64, 8, 8),
        (64, 32, 2),
    ],
)
def test_compute_dynamic_pytest_workers_scales_by_worktree_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cpu_count: int,
    worktrees: int,
    expected: int,
) -> None:
    monkeypatch.delenv("FRACTALPUS_PYTEST_WORKERS", raising=False)
    monkeypatch.setattr(ci_local.os, "cpu_count", lambda: cpu_count)

    def _fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(
            args=args[0],
            returncode=0,
            stdout=_fake_worktree_porcelain(worktrees),
            stderr="",
        )

    monkeypatch.setattr(ci_local.subprocess, "run", _fake_run)
    assert ci_local.compute_dynamic_pytest_workers(tmp_path) == expected


def test_compute_dynamic_pytest_workers_env_override_and_invalid_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ci_local.os, "cpu_count", lambda: 16)
    monkeypatch.setattr(
        ci_local.subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(
            args=a[0], returncode=0, stdout=_fake_worktree_porcelain(8), stderr=""
        ),
    )

    monkeypatch.setenv("FRACTALPUS_PYTEST_WORKERS", "6")
    assert ci_local.compute_dynamic_pytest_workers(tmp_path) == 6

    for bad_val in ("0", "-3", "auto", "not-a-number"):
        monkeypatch.setenv("FRACTALPUS_PYTEST_WORKERS", bad_val)
        assert ci_local.compute_dynamic_pytest_workers(tmp_path) == 2


def test_gate_steps_use_dynamic_worker_count_instead_of_auto(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "tests").mkdir()
    monkeypatch.setattr(ci_local, "has_xdist", lambda: True)
    monkeypatch.setattr(ci_local, "compute_dynamic_pytest_workers", lambda _root: 5)

    fast_steps = ci_local.build_fast_gate_steps(tmp_path, ["tests"])
    fast_pytest = [s for s in fast_steps if s["name"] == "pytest"][0]["command"]
    assert "-n" in fast_pytest
    assert fast_pytest[fast_pytest.index("-n") + 1] == "5"
    assert "auto" not in fast_pytest

    pre_pr_steps = ci_local.build_pre_pr_parity_steps(tmp_path, ["tests"])
    pre_pr_pytest = [s for s in pre_pr_steps if s["name"] == "pytest"][0]["command"]
    assert "-n" in pre_pr_pytest
    assert pre_pr_pytest[pre_pr_pytest.index("-n") + 1] == "5"
    assert "auto" not in pre_pr_pytest


def test_collect_changed_files_excludes_ops_runtime_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ci_local,
        "discover_changed_files",
        lambda _root, base_ref="origin/main": [
            ".ops/CURRENT.md",
            ".ops/MISSION.json",
            ".ops/pre_pr_receipts/deadbeef.json",
            ".ops\\runtime\\scratch.txt",
            "fractalpus/ci_local.py",
            "tests/test_ci_local_dynamic_workers.py",
        ],
    )

    changed = ci_local.collect_changed_files(tmp_path, "origin/main")
    assert changed == [
        "fractalpus/ci_local.py",
        "tests/test_ci_local_dynamic_workers.py",
    ]


def test_migrate_repo_config_upgrades_sniper_max_files_10_to_20_idempotently(
    tmp_path: Path,
) -> None:
    plugin_root = Path(__file__).resolve().parent.parent
    repo_dir = tmp_path / "repo"
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True)

    cfg_path = ops_dir / "fractalpus.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "topology": {"sniper_max_files": 10},
                "adaptive_topology": {"sniper_max_files": 10, "direct_l1_cos_ops": True},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    first = migrations.migrate_repo_config(repo_dir, plugin_root)
    assert first["changed"] is True
    updated = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert updated["topology"]["sniper_max_files"] == 20
    assert updated["adaptive_topology"]["sniper_max_files"] == 20

    second = migrations.migrate_repo_config(repo_dir, plugin_root)
    assert second["changed"] is False


def test_migrate_repo_config_never_downgrades_higher_sniper_max_files(
    tmp_path: Path,
) -> None:
    plugin_root = Path(__file__).resolve().parent.parent
    repo_dir = tmp_path / "repo-custom"
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True)

    cfg_path = ops_dir / "fractalpus.json"
    cfg_path.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "topology": {"sniper_max_files": 30},
                "adaptive_topology": {"sniper_max_files": 25, "direct_l1_cos_ops": True},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    migrations.migrate_repo_config(repo_dir, plugin_root)
    updated = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert updated["topology"]["sniper_max_files"] == 30
    assert updated["adaptive_topology"]["sniper_max_files"] == 25
