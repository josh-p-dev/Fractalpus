"""Behavioral and latency tests for incremental guard modes."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ANTI_THEATER = REPO_ROOT / "scripts" / "anti_theater_guard.py"
NO_WINDOW_GATE = REPO_ROOT / "scripts" / "windows_no_window_gate.py"


def _silent_kwargs() -> dict[str, int]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _run_py(script: Path, *args: str, cwd: Path = REPO_ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(script), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0,
    )


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if sys.platform == "win32" else 0,
    )


def _init_temp_git_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "clean.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "clean.py")
    _git(repo, "commit", "-m", "initial")


def test_help_preserves_existing_and_adds_incremental_flags() -> None:
    atg = _run_py(ANTI_THEATER, "--help")
    assert atg.returncode == 0
    for flag in ("--repo-root", "--format", "--strict", "--diff-base", "--files", "--changed-files", "--git-diff", "--base"):
        assert flag in atg.stdout

    nwg = _run_py(NO_WINDOW_GATE, "--help")
    assert nwg.returncode == 0
    for flag in ("--diff-base", "--paths", "--strict-roots", "--json", "--base", "--git-diff", "--changed-files"):
        assert flag in nwg.stdout


def test_anti_theater_changed_files_pass_and_fail(tmp_path: Path) -> None:
    clean = tmp_path / "clean_mod.py"
    clean.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    res_ok = _run_py(ANTI_THEATER, "--repo-root", str(tmp_path), "--changed-files", str(clean), "--strict")
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr

    bad = tmp_path / "bad_mod.py"
    bad.write_text(
        "def run_ablation() -> dict:\n    return {'passed': False, 'score': 0.0}\n",
        encoding="utf-8",
    )
    res_bad = _run_py(ANTI_THEATER, "--repo-root", str(tmp_path), "--changed-files", str(bad), "--strict")
    assert res_bad.returncode != 0
    assert "hardcoded_ablation_stub" in res_bad.stdout


def test_windows_no_window_changed_files_pass_and_fail(tmp_path: Path) -> None:
    clean = tmp_path / "clean_sp.py"
    clean.write_text(
        "import subprocess\n"
        "def f():\n"
        "    return subprocess.run(['echo', 'ok'], creationflags=0x08000000, check=False)\n",
        encoding="utf-8",
    )
    res_ok = _run_py(NO_WINDOW_GATE, "--changed-files", str(clean))
    assert res_ok.returncode == 0, res_ok.stdout + res_ok.stderr

    bad = tmp_path / "bad_sp.py"
    bad.write_text(
        "import subprocess\n"
        "def f():\n"
        "    return subprocess.run(['echo', 'bad'], check=False)\n",
        encoding="utf-8",
    )
    res_bad = _run_py(NO_WINDOW_GATE, "--changed-files", str(bad))
    assert res_bad.returncode != 0
    assert "missing windows_silent_subprocess_kwargs()" in res_bad.stdout


def test_git_diff_skips_nested_ops_worktrees(tmp_path: Path) -> None:
    _init_temp_git_repo(tmp_path)

    nested = tmp_path / ".ops" / "worktrees" / "wt1"
    nested.mkdir(parents=True)
    nested_bad = nested / "bad_nested.py"
    nested_bad.write_text(
        "import subprocess\n"
        "def run_ablation() -> dict:\n"
        "    subprocess.run(['echo', 'nested'], check=False)\n"
        "    return {'passed': False, 'score': 0.0}\n",
        encoding="utf-8",
    )

    real_change = tmp_path / "ok_change.py"
    real_change.write_text("X = 42\n", encoding="utf-8")

    atg = _run_py(ANTI_THEATER, "--repo-root", str(tmp_path), "--git-diff", "--base", "main", "--strict")
    assert atg.returncode == 0, atg.stdout + atg.stderr
    assert "scanned 1 files" in atg.stdout

    nwg = _run_py(NO_WINDOW_GATE, "--git-diff", "--base", "main", cwd=tmp_path)
    assert nwg.returncode == 0, nwg.stdout + nwg.stderr
    assert "1 file(s) scanned" in nwg.stdout


def test_incremental_latency_under_1s() -> None:
    sample_files = [
        "scripts/windows_no_window_gate.py",
        "tests/test_incremental_guard_under_1s.py",
    ]

    t0 = time.perf_counter()
    atg = _run_py(ANTI_THEATER, "--changed-files", *sample_files, "--strict")
    atg_elapsed = time.perf_counter() - t0
    assert atg.returncode == 0, atg.stdout + atg.stderr
    assert atg_elapsed < 1.0, f"anti_theater_guard incremental took {atg_elapsed:.3f}s (>=1.0s)"

    t1 = time.perf_counter()
    nwg = _run_py(NO_WINDOW_GATE, "--changed-files", *sample_files)
    nwg_elapsed = time.perf_counter() - t1
    assert nwg.returncode == 0, nwg.stdout + nwg.stderr
    assert nwg_elapsed < 1.0, f"windows_no_window_gate incremental took {nwg_elapsed:.3f}s (>=1.0s)"
