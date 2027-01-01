"""Behavioral tests for incremental --changed-files and --git-diff scoping in drift gates."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ANTI_APP_GATE = REPO_ROOT / "scripts" / "anti_app_overfit_gate.py"
NO_LEGACY_GATE = REPO_ROOT / "scripts" / "no_cul_gate.py"

FORBIDDEN_APP = "blen" + "der"
LEGACY_TOKEN = "c" + "ul"


def _run_gate(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(script), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True, capture_output=True)


def _commit_all(repo: Path, message: str) -> None:
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", message], check=True, capture_output=True)


def test_anti_app_overfit_gate_changed_files_and_default(tmp_path: Path) -> None:
    gh_dir = tmp_path / "fractalpus" / "ghost_hands"
    gh_dir.mkdir(parents=True)
    clean_file = gh_dir / "clean.py"
    dirty_file = gh_dir / "dirty.py"
    clean_file.write_text("VALUE = 1\n", encoding="utf-8")
    dirty_file.write_text(f'APP = "{FORBIDDEN_APP}"\n', encoding="utf-8")

    # Clean changed file passes even though another file in the repo violates.
    res_clean = _run_gate(
        ANTI_APP_GATE,
        "--repo-root",
        str(tmp_path),
        "--changed-files",
        "fractalpus/ghost_hands/clean.py",
        "fractalpus/ghost_hands/deleted_missing.py",
        "--json",
    )
    assert res_clean.returncode == 0, res_clean.stdout + res_clean.stderr
    assert json.loads(res_clean.stdout)["counts"]["total"] == 0

    # Violating changed file (comma-separated ergonomics) is caught.
    res_dirty = _run_gate(
        ANTI_APP_GATE,
        "--repo-root",
        str(tmp_path),
        "--changed-files",
        "fractalpus/ghost_hands/clean.py,fractalpus/ghost_hands/dirty.py",
        "--json",
    )
    assert res_dirty.returncode == 1
    assert json.loads(res_dirty.stdout)["counts"]["total"] == 1

    # Default full-tree mode still catches the violation.
    res_full = _run_gate(ANTI_APP_GATE, "--repo-root", str(tmp_path), "--json")
    assert res_full.returncode == 1
    assert json.loads(res_full.stdout)["counts"]["total"] == 1


def test_anti_app_overfit_gate_git_diff(tmp_path: Path) -> None:
    gh_dir = tmp_path / "fractalpus" / "ghost_hands"
    gh_dir.mkdir(parents=True)
    (gh_dir / "preexisting.py").write_text(f'APP = "{FORBIDDEN_APP}"\n', encoding="utf-8")
    _init_git_repo(tmp_path)
    _commit_all(tmp_path, "initial")

    # Add a clean changed file after base commit.
    added_clean = gh_dir / "added_clean.py"
    added_clean.write_text("X = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "fractalpus/ghost_hands/added_clean.py"], check=True)
    res_clean = _run_gate(
        ANTI_APP_GATE,
        "--repo-root",
        str(tmp_path),
        "--git-diff",
        "--base",
        "HEAD",
        "--json",
    )
    assert res_clean.returncode == 0, res_clean.stdout + res_clean.stderr

    # Modify a file with a forbidden app name; --git-diff catches it.
    added_clean.write_text(f'APP = "{FORBIDDEN_APP}"\n', encoding="utf-8")
    res_dirty = _run_gate(
        ANTI_APP_GATE,
        "--repo-root",
        str(tmp_path),
        "--git-diff",
        "--base",
        "HEAD",
        "--json",
    )
    assert res_dirty.returncode == 1
    assert json.loads(res_dirty.stdout)["counts"]["total"] == 1


def test_no_legacy_gate_changed_files_and_default(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "fractalpus"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "clean.py").write_text("OK = True\n", encoding="utf-8")
    (pkg_dir / "dirty.py").write_text(f"def {LEGACY_TOKEN}_run():\n    pass\n", encoding="utf-8")

    # Clean changed file passes even though another file in the repo violates.
    res_clean = _run_gate(
        NO_LEGACY_GATE,
        "--repo-root",
        str(tmp_path),
        "--changed-files",
        "fractalpus/clean.py",
        "fractalpus/missing.py",
        "--json",
    )
    assert res_clean.returncode == 0, res_clean.stdout + res_clean.stderr
    assert json.loads(res_clean.stdout)["counts"]["total"] == 0

    # Violating changed file is caught.
    res_dirty = _run_gate(
        NO_LEGACY_GATE,
        "--repo-root",
        str(tmp_path),
        "--changed-files",
        "fractalpus/dirty.py",
        "--json",
    )
    assert res_dirty.returncode == 1
    assert json.loads(res_dirty.stdout)["counts"]["total"] == 1

    # Default full-tree mode still catches the violation.
    res_full = _run_gate(NO_LEGACY_GATE, "--repo-root", str(tmp_path), "--json")
    assert res_full.returncode == 1
    assert json.loads(res_full.stdout)["counts"]["total"] == 1


def test_no_legacy_gate_git_diff(tmp_path: Path) -> None:
    pkg_dir = tmp_path / "fractalpus"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "preexisting.py").write_text(f"def {LEGACY_TOKEN}_old():\n    pass\n", encoding="utf-8")
    _init_git_repo(tmp_path)
    _commit_all(tmp_path, "initial")

    new_file = pkg_dir / "new_file.py"
    new_file.write_text("Y = 3\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "fractalpus/new_file.py"], check=True)
    res_clean = _run_gate(
        NO_LEGACY_GATE,
        "--repo-root",
        str(tmp_path),
        "--git-diff",
        "--base",
        "HEAD",
        "--json",
    )
    assert res_clean.returncode == 0, res_clean.stdout + res_clean.stderr

    new_file.write_text(f"def {LEGACY_TOKEN}_new():\n    pass\n", encoding="utf-8")
    res_dirty = _run_gate(
        NO_LEGACY_GATE,
        "--repo-root",
        str(tmp_path),
        "--git-diff",
        "--base",
        "HEAD",
        "--json",
    )
    assert res_dirty.returncode == 1
    assert json.loads(res_dirty.stdout)["counts"]["total"] == 1
