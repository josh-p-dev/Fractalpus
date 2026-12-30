"""Tests for native Blood S0 autopilot bridge, parity, fail-closed fallback, and benchmark."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.disk_worktree_watchdog import (
    DEFAULT_MIN_AGE_SECONDS,
    DiskWorktreeWatchdog,
)
from fractalpus.autopilot.native_tick_bridge import (
    measure_tick_benchmark,
    resolve_autopilot_native_bin,
    run_native_autopilot_tick,
    run_native_worktree_scan,
)

DEFAULT_NATIVE_BIN = Path(r"D:\Fractalpus-ops\runs\s0_autopilot_4612\bin\fractalpus-autopilot.exe")
TEST_MIN_AGE_SECONDS = 1800.0


def _norm(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _find_live_native_bin() -> Path | None:
    env_bin = os.environ.get("FRACTALPUS_AUTOPILOT_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin).expanduser()
        if candidate.is_file():
            return candidate
    if DEFAULT_NATIVE_BIN.is_file():
        return DEFAULT_NATIVE_BIN
    return None


def _backdate_worktree(wt_path: Path, age_seconds: float) -> None:
    old_ts = time.time() - age_seconds
    git_entry = wt_path / ".git"
    if git_entry.exists():
        os.utime(git_entry, (old_ts, old_ts))
    os.utime(wt_path, (old_ts, old_ts))


def _make_stub_executable(tmp_path: Path, name: str, python_body: str) -> Path:
    """Create a real runnable executable shim invoking Python with the given body."""
    script_path = tmp_path / f"{name}.py"
    script_path.write_text(python_body, encoding="utf-8")
    if os.name == "nt":
        shim_path = tmp_path / f"{name}.cmd"
        shim_path.write_text(
            f'@echo off\r\n"{sys.executable}" "{script_path}" %*\r\n',
            encoding="utf-8",
        )
        return shim_path
    shim_path = tmp_path / f"{name}.sh"
    shim_path.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{script_path}" "$@"\n',
        encoding="utf-8",
    )
    shim_path.chmod(shim_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return shim_path


@dataclass
class MultiWorktreeFixture:
    repo_root: Path
    shifts_dir: Path
    inbox_dir: Path
    state_file: Path
    worktrees: dict[str, Path]
    expected_protected: dict[str, str]
    expected_stale_merged: list[str]


@pytest.fixture
def multi_worktree_repo(tmp_path: Path) -> MultiWorktreeFixture:
    """Create a real multi-worktree git repo covering every protection reason."""
    repo = tmp_path / "repo"
    wt_root = tmp_path / "wts"
    shifts_dir = tmp_path / "shifts"
    inbox_dir = tmp_path / "inbox"
    state_file = tmp_path / "state" / "heartbeat_state.json"

    repo.mkdir()
    wt_root.mkdir()
    shifts_dir.mkdir()
    inbox_dir.mkdir()

    _run_git(repo, "init", "-b", "main")
    _run_git(repo, "config", "user.email", "bench-tests@example.invalid")
    _run_git(repo, "config", "user.name", "Bench Tests")
    _run_git(repo, "config", "commit.gpgsign", "false")

    # C1: ancestor commit that stale merged worktrees will point to.
    (repo / "base.txt").write_text("base commit\n", encoding="utf-8")
    _run_git(repo, "add", "base.txt")
    _run_git(repo, "commit", "-m", "initial commit")
    c1 = _run_git(repo, "rev-parse", "HEAD")

    # C2: advance main so C1 != base_head while C1 remains merged into HEAD.
    (repo / "main_tip.txt").write_text("main tip\n", encoding="utf-8")
    _run_git(repo, "add", "main_tip.txt")
    _run_git(repo, "commit", "-m", "advance main")
    c2 = _run_git(repo, "rev-parse", "HEAD")

    old_age = TEST_MIN_AGE_SECONDS + 3600.0

    # 1. Locked worktree
    wt_locked = wt_root / "wt_locked"
    _run_git(repo, "worktree", "add", "-b", "feat/locked", str(wt_locked), c1)
    _run_git(repo, "worktree", "lock", str(wt_locked))

    # 2. Protected branch (master)
    wt_protected = wt_root / "wt_protected"
    _run_git(repo, "worktree", "add", "-b", "master", str(wt_protected), c1)
    _backdate_worktree(wt_protected, old_age)

    # 3. Active worktree (referenced by non-retired shift card in shifts_dir)
    wt_active = wt_root / "wt_active"
    _run_git(repo, "worktree", "add", "-b", "feat/active", str(wt_active), c1)
    _backdate_worktree(wt_active, old_age)
    (shifts_dir / "active_shift.json").write_text(
        json.dumps(
            {
                "shift_id": "shift-active-01",
                "status": "active",
                "active": True,
                "retired": False,
                "worktree_path": str(wt_active),
                "branch": "feat/active",
            }
        ),
        encoding="utf-8",
    )

    # 4. Missing directory (removed without git worktree prune)
    wt_missing = wt_root / "wt_missing"
    _run_git(repo, "worktree", "add", "-b", "feat/missing", str(wt_missing), c1)
    shutil.rmtree(wt_missing)

    # 5. Dirty worktree (uncommitted file)
    wt_dirty = wt_root / "wt_dirty"
    _run_git(repo, "worktree", "add", "-b", "feat/dirty", str(wt_dirty), c1)
    (wt_dirty / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")
    _backdate_worktree(wt_dirty, old_age)

    # 6. Unmerged worktree (commit not reachable from main HEAD)
    wt_unmerged = wt_root / "wt_unmerged"
    _run_git(repo, "worktree", "add", "-b", "feat/unmerged", str(wt_unmerged), c1)
    (wt_unmerged / "unmerged.txt").write_text("unmerged work\n", encoding="utf-8")
    _run_git(wt_unmerged, "add", "unmerged.txt")
    _run_git(wt_unmerged, "commit", "-m", "unmerged commit")
    _backdate_worktree(wt_unmerged, old_age)

    # 7. Recent worktree (fresh mtime < min_age_seconds)
    wt_recent = wt_root / "wt_recent"
    _run_git(repo, "worktree", "add", "-b", "feat/recent", str(wt_recent), c1)

    # 8. Fresh branch with no commits (head == base_head, backdated past min_age_seconds)
    wt_fresh_no_commits = wt_root / "wt_fresh_no_commits"
    _run_git(repo, "worktree", "add", "-b", "feat/fresh-no-commits", str(wt_fresh_no_commits), c2)
    _backdate_worktree(wt_fresh_no_commits, old_age)

    # 9. Genuine stale merged worktree (merged ancestor != base_head, clean, unlocked, old)
    wt_stale_merged = wt_root / "wt_stale_merged"
    _run_git(repo, "worktree", "add", "-b", "feat/stale-merged", str(wt_stale_merged), c1)
    _backdate_worktree(wt_stale_merged, old_age)

    worktrees = {
        "main": repo,
        "locked": wt_locked,
        "protected": wt_protected,
        "active": wt_active,
        "missing": wt_missing,
        "dirty": wt_dirty,
        "unmerged": wt_unmerged,
        "recent": wt_recent,
        "fresh_no_commits": wt_fresh_no_commits,
        "stale_merged": wt_stale_merged,
    }
    expected_protected = {
        _norm(repo): "main_worktree",
        _norm(wt_locked): "locked_worktree",
        _norm(wt_protected): "protected_branch:master",
        _norm(wt_active): "active_worktree",
        _norm(wt_missing): "missing_directory",
        _norm(wt_dirty): "dirty_worktree",
        _norm(wt_unmerged): "unmerged_worktree",
        _norm(wt_recent): "recent_worktree",
        _norm(wt_fresh_no_commits): "fresh_branch_no_commits",
    }
    expected_stale_merged = [_norm(wt_stale_merged)]

    return MultiWorktreeFixture(
        repo_root=repo,
        shifts_dir=shifts_dir,
        inbox_dir=inbox_dir,
        state_file=state_file,
        worktrees=worktrees,
        expected_protected=expected_protected,
        expected_stale_merged=expected_stale_merged,
    )


def _normalize_protected_map(raw: dict[str, str]) -> dict[str, str]:
    return {_norm(k): v for k, v in raw.items()}


def test_python_reference_classifies_all_protection_reasons(
    multi_worktree_repo: MultiWorktreeFixture,
) -> None:
    fx = multi_worktree_repo
    watchdog = DiskWorktreeWatchdog(
        fx.repo_root,
        min_age_seconds=TEST_MIN_AGE_SECONDS,
        protected_branches=("main", "master"),
        shifts_dir=fx.shifts_dir,
    )
    receipt = watchdog.sweep(dry_run=True, base_ref="HEAD")
    assert receipt.total_worktrees == len(fx.worktrees)
    assert [_norm(p) for p in receipt.stale_merged_candidates] == fx.expected_stale_merged
    assert _normalize_protected_map(receipt.skipped_protected) == fx.expected_protected


def test_fallback_absent_explicit_native_bin_does_not_use_env(
    multi_worktree_repo: MultiWorktreeFixture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fx = multi_worktree_repo
    env_stub = _make_stub_executable(tmp_path, "env_stub", "import sys; sys.exit(0)\n")
    monkeypatch.setenv("FRACTALPUS_AUTOPILOT_BIN", str(env_stub))

    missing_explicit = tmp_path / "does-not-exist.exe"
    assert resolve_autopilot_native_bin(native_bin=missing_explicit, repo_root=fx.repo_root) is None

    res = run_native_worktree_scan(
        fx.repo_root,
        shifts_dir=fx.shifts_dir,
        min_age_seconds=TEST_MIN_AGE_SECONDS,
        native_bin=missing_explicit,
    )
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["backend"] == "python_fallback"
    assert res["fallback_reason"] == "binary_not_found"
    assert res["binary_path"] is None
    assert [_norm(p) for p in res["stale_merged_candidates"]] == fx.expected_stale_merged
    assert _normalize_protected_map(res["skipped_protected"]) == fx.expected_protected


def test_fallback_prefer_native_disabled(multi_worktree_repo: MultiWorktreeFixture) -> None:
    fx = multi_worktree_repo
    res = run_native_worktree_scan(
        fx.repo_root,
        shifts_dir=fx.shifts_dir,
        min_age_seconds=TEST_MIN_AGE_SECONDS,
        prefer_native=False,
    )
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["backend"] == "python_fallback"
    assert res["fallback_reason"] == "prefer_native_disabled"
    assert [_norm(p) for p in res["stale_merged_candidates"]] == fx.expected_stale_merged


def test_fallback_nonzero_exit_stub(
    multi_worktree_repo: MultiWorktreeFixture,
    tmp_path: Path,
) -> None:
    fx = multi_worktree_repo
    stub = _make_stub_executable(tmp_path, "nonzero_stub", "import sys; sys.exit(7)\n")

    res = run_native_worktree_scan(
        fx.repo_root,
        shifts_dir=fx.shifts_dir,
        min_age_seconds=TEST_MIN_AGE_SECONDS,
        native_bin=stub,
    )
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["backend"] == "python_fallback"
    assert str(res["fallback_reason"]).startswith("nonzero_exit")


def test_fallback_malformed_json_stub(
    multi_worktree_repo: MultiWorktreeFixture,
    tmp_path: Path,
) -> None:
    fx = multi_worktree_repo
    stub = _make_stub_executable(
        tmp_path,
        "malformed_stub",
        'print("{not valid json")\n',
    )

    res = run_native_worktree_scan(
        fx.repo_root,
        shifts_dir=fx.shifts_dir,
        min_age_seconds=TEST_MIN_AGE_SECONDS,
        native_bin=stub,
    )
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["backend"] == "python_fallback"
    assert res["fallback_reason"] == "malformed_json"


def _valid_worktree_payload(repo_root: Path) -> dict[str, Any]:
    return {
        "ok": True,
        "schema_version": "1.0",
        "backend": "native_blood_s0",
        "repo_path": str(repo_root),
        "base_ref": "HEAD",
        "base_head": "0" * 40,
        "total_worktrees": 0,
        "stale_merged_candidates": [],
        "skipped_protected": {},
        "worktrees": [],
        "elapsed_ms": 1.0,
        "epoch_sec": 1798310000,
    }


@pytest.mark.parametrize(
    "case_name",
    ["missing_fields", "ok_false", "wrong_backend", "nan_elapsed_ms"],
)
def test_fallback_schema_mismatch_stubs(
    multi_worktree_repo: MultiWorktreeFixture,
    tmp_path: Path,
    case_name: str,
) -> None:
    fx = multi_worktree_repo
    if case_name == "missing_fields":
        raw_json = "{}"
    elif case_name == "ok_false":
        payload = _valid_worktree_payload(fx.repo_root)
        payload["ok"] = False
        raw_json = json.dumps(payload)
    elif case_name == "wrong_backend":
        payload = _valid_worktree_payload(fx.repo_root)
        payload["backend"] = "unexpected_backend"
        raw_json = json.dumps(payload)
    else:
        payload = _valid_worktree_payload(fx.repo_root)
        raw_json = json.dumps(payload).replace('"elapsed_ms": 1.0', '"elapsed_ms": NaN')

    stub = _make_stub_executable(
        tmp_path,
        f"schema_{case_name}",
        f"print({raw_json!r})\n",
    )

    res = run_native_worktree_scan(
        fx.repo_root,
        shifts_dir=fx.shifts_dir,
        min_age_seconds=TEST_MIN_AGE_SECONDS,
        native_bin=stub,
    )
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["backend"] == "python_fallback"
    reason = str(res["fallback_reason"])
    assert "schema_mismatch" in reason or reason == "malformed_json"


def test_fallback_timeout_stub(
    multi_worktree_repo: MultiWorktreeFixture,
    tmp_path: Path,
) -> None:
    fx = multi_worktree_repo
    stub = _make_stub_executable(
        tmp_path,
        "timeout_stub",
        "import time; time.sleep(2.0)\n",
    )

    res = run_native_worktree_scan(
        fx.repo_root,
        shifts_dir=fx.shifts_dir,
        min_age_seconds=TEST_MIN_AGE_SECONDS,
        native_bin=stub,
        timeout_s=0.2,
    )
    assert res["ok"] is True
    assert res["used_native"] is False
    assert res["backend"] == "python_fallback"
    assert res["fallback_reason"] == "timeout"


def test_autopilot_tick_dry_run_fallback_does_not_mutate_state(
    multi_worktree_repo: MultiWorktreeFixture,
) -> None:
    fx = multi_worktree_repo
    res = run_native_autopilot_tick(
        fx.repo_root,
        shifts_dir=fx.shifts_dir,
        inbox_dir=fx.inbox_dir,
        state_file=fx.state_file,
        min_age_seconds=DEFAULT_MIN_AGE_SECONDS,
        dry_run=True,
        prefer_native=False,
    )
    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["used_native"] is False
    assert res["backend"] == "python_fallback"
    assert res["fallback_reason"] == "prefer_native_disabled"
    assert isinstance(res["heartbeat"], dict)
    assert isinstance(res["worktree_hygiene"], dict)
    assert list(fx.inbox_dir.iterdir()) == []
    assert not fx.state_file.exists()


def test_live_native_worktree_scan_exact_parity(
    multi_worktree_repo: MultiWorktreeFixture,
) -> None:
    native_bin = _find_live_native_bin()
    if native_bin is None:
        pytest.skip(f"Native Blood S0 binary not built yet at {DEFAULT_NATIVE_BIN}")

    fx = multi_worktree_repo
    py_receipt = DiskWorktreeWatchdog(
        fx.repo_root,
        min_age_seconds=TEST_MIN_AGE_SECONDS,
        protected_branches=("main", "master"),
        shifts_dir=fx.shifts_dir,
    ).sweep(dry_run=True, base_ref="HEAD")

    native_res = run_native_worktree_scan(
        fx.repo_root,
        shifts_dir=fx.shifts_dir,
        base_ref="HEAD",
        min_age_seconds=TEST_MIN_AGE_SECONDS,
        protected_branches=("main", "master"),
        native_bin=native_bin,
    )

    assert native_res["ok"] is True
    assert native_res["used_native"] is True
    assert native_res["backend"] == "native_blood_s0"
    assert native_res["fallback_reason"] is None
    assert native_res["total_worktrees"] == py_receipt.total_worktrees
    assert sorted(_norm(p) for p in native_res["stale_merged_candidates"]) == sorted(
        _norm(p) for p in py_receipt.stale_merged_candidates
    )
    assert _normalize_protected_map(native_res["skipped_protected"]) == _normalize_protected_map(
        py_receipt.skipped_protected
    )


def test_live_native_autopilot_tick_dry_run_no_mutation(
    multi_worktree_repo: MultiWorktreeFixture,
) -> None:
    native_bin = _find_live_native_bin()
    if native_bin is None:
        pytest.skip(f"Native Blood S0 binary not built yet at {DEFAULT_NATIVE_BIN}")

    fx = multi_worktree_repo
    res = run_native_autopilot_tick(
        fx.repo_root,
        shifts_dir=fx.shifts_dir,
        inbox_dir=fx.inbox_dir,
        state_file=fx.state_file,
        base_ref="HEAD",
        min_age_seconds=TEST_MIN_AGE_SECONDS,
        protected_branches=("main", "master"),
        dry_run=True,
        native_bin=native_bin,
    )

    assert res["ok"] is True
    assert res["used_native"] is True
    assert res["backend"] == "native_blood_s0"
    assert res["fallback_reason"] is None
    assert res["dry_run"] is True
    assert isinstance(res["heartbeat"], dict)
    assert res["heartbeat"].get("ok") is True
    assert isinstance(res["worktree_hygiene"], dict)
    assert res["worktree_hygiene"].get("ok") is True
    assert list(fx.inbox_dir.iterdir()) == []
    assert not fx.state_file.exists()


def test_live_native_10_tick_benchmark(
    multi_worktree_repo: MultiWorktreeFixture,
    tmp_path: Path,
) -> None:
    native_bin = _find_live_native_bin()
    if native_bin is None:
        pytest.skip(f"Native Blood S0 binary not built yet at {DEFAULT_NATIVE_BIN}")

    fx = multi_worktree_repo
    bench = measure_tick_benchmark(
        fx.repo_root,
        ticks=10,
        warmup_ticks=1,
        dry_run=True,
        shifts_dir=fx.shifts_dir,
        inbox_dir=fx.inbox_dir,
        state_file=fx.state_file,
        base_ref="HEAD",
        min_age_seconds=TEST_MIN_AGE_SECONDS,
        protected_branches=("main", "master"),
        ancestry_cache_path=tmp_path / "wh_ancestry_cache.txt",
        native_bin=native_bin,
    )

    print("\nBENCHMARK_RECEIPT=" + json.dumps(bench, sort_keys=True))

    assert bench["used_native_all"] is True, f"Not all ticks used native backend: {bench}"
    native_stats = bench.get("native_elapsed_ms")
    assert isinstance(native_stats, dict), f"Missing native_elapsed_ms stats: {bench}"
    assert isinstance(native_stats.get("p95_ms"), (int, float))
    assert native_stats["p95_ms"] < 50.0, f"native_elapsed_ms p95 exceeded 50ms: {native_stats}"
