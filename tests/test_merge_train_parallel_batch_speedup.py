"""Tests for parallel PR batch-watch, bisect concurrency, and Windows no-window compliance."""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.merge_train_cells import git_exec, train_runner
from fractalpus.merge_train_cells._common import EvalResult


def test_resolve_branch_shas_parallel_preserves_order_and_runs_concurrently(tmp_path: Path) -> None:
    branches = ["feat/a", "feat/missing-1", "feat/b", "feat/c", "feat/missing-2"]
    active = 0
    max_active = 0
    lock = threading.Lock()
    barrier = threading.Barrier(len(branches), timeout=5.0)

    def fake_run_git(args: list[str], *, cwd: Path, check: bool = False) -> subprocess.CompletedProcess[str]:
        nonlocal active, max_active
        del cwd, check
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            barrier.wait()
            time.sleep(0.02)
            target = args[-1].removesuffix("^{commit}")
            if "missing" in target:
                return subprocess.CompletedProcess(["git", *args], 128, "", "not found")
            return subprocess.CompletedProcess(["git", *args], 0, f"sha-{target}\n", "")
        finally:
            with lock:
                active -= 1

    start = time.monotonic()
    shas, missing = train_runner._resolve_branch_shas_parallel(
        branches, cwd=tmp_path, run_git_fn=fake_run_git
    )
    elapsed = time.monotonic() - start

    assert max_active == len(branches)
    assert elapsed < 2.0
    assert shas == {"feat/a": "sha-feat/a", "feat/b": "sha-feat/b", "feat/c": "sha-feat/c"}
    assert missing == ["feat/missing-1", "feat/missing-2"]


def test_bisect_ghprits_evaluates_halves_concurrently_and_isolates_culprits() -> None:
    branches = ["b1", "b2", "bad1", "b4", "b5", "bad2", "b7", "b8"]
    active = 0
    max_active = 0
    lock = threading.Lock()

    def eval_fn(subset: list[str]) -> EvalResult:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.05)
            failed = "bad1" in subset or "bad2" in subset
            return EvalResult(
                passed=not failed,
                ref_name="_train/test",
                worktree_path="/tmp/test",
                failure_stage="tests" if failed else None,
            )
        finally:
            with lock:
                active -= 1

    culprits, clean, trace = train_runner._bisect_ghprits(branches, eval_fn)

    assert max_active >= 2
    assert culprits == ["bad1", "bad2"]
    assert clean == ["b1", "b2", "b4", "b5", "b7", "b8"]
    assert len(trace) > 0


def test_bisect_ghprits_isolates_interaction_culprits() -> None:
    branches = ["a", "b", "c", "d"]

    def eval_fn(subset: list[str]) -> EvalResult:
        conflict = ("b" in subset) and ("d" in subset)
        return EvalResult(
            passed=not conflict,
            ref_name="_train/test",
            worktree_path="/tmp/test",
            failure_stage="merge_conflict" if conflict else None,
        )

    culprits, clean, _trace = train_runner._bisect_ghprits(branches, eval_fn)
    assert culprits == ["b", "d"]
    assert clean == ["a", "c"]


def test_git_exec_sets_create_no_window_on_nt(monkeypatch: Any, tmp_path: Path) -> None:
    recorded_kwargs: list[dict[str, Any]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_kwargs.append({"argv": argv, **kwargs})
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")

    monkeypatch.setattr(git_exec.subprocess, "run", fake_run)
    monkeypatch.setattr(git_exec.os, "name", "nt")

    git_exec._run_git(["status"], cwd=tmp_path)
    assert recorded_kwargs
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    assert (recorded_kwargs[-1].get("creationflags", 0) & no_window) == no_window

    class DummyProc:
        pid = 12345

        def kill(self) -> None:
            pass

    git_exec._kill_process_group(DummyProc())  # type: ignore[arg-type]
    assert (recorded_kwargs[-1].get("creationflags", 0) & no_window) == no_window
    assert os.name in ("nt", "posix")
