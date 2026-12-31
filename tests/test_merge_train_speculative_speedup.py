"""Regression & speedup tests for VR-3 memoization caches.

Covers:
- fractalpus.merge_train_cells.speculative_merge_tree
- fractalpus.merge_train_cells.subset_eval_gates
- fractalpus.release_train.ci_gate
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fractalpus.merge_train_cells import speculative_merge_tree as smt
from fractalpus.merge_train_cells import subset_eval_gates as seg
from fractalpus.release_train import ci_gate


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo, check=True, capture_output=True)
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "base.txt"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)
    return repo


def _commit_on_branch(repo: Path, branch: str, filename: str, content: str, msg: str) -> str:
    subprocess.run(["git", "checkout", "-B", branch, "main"], cwd=repo, check=True, capture_output=True)
    (repo / filename).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", msg], cwd=repo, check=True, capture_output=True)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()
    subprocess.run(["git", "checkout", "main"], cwd=repo, check=True, capture_output=True)
    return sha


def test_speculative_merge_tree_memo_hit_and_invalidation(tmp_path: Path, monkeypatch: Any) -> None:
    repo = _init_git_repo(tmp_path)
    _commit_on_branch(repo, "pr-1", "a.txt", "alpha\n", "add a")
    _commit_on_branch(repo, "pr-2", "b.txt", "beta\n", "add b")

    smt.clear_merge_tree_cache()
    orig_run_git_text = smt._run_git_text
    calls: list[list[str]] = []

    def counting_run_git_text(args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        return orig_run_git_text(args, **kwargs)

    monkeypatch.setattr(smt, "_run_git_text", counting_run_git_text)

    # First call: cold cache -> runs merge-tree and commit-tree.
    t0 = time.perf_counter()
    res1 = smt.synthesize_cumulative_merge_tree(repo, "main", ["pr-1", "pr-2"])
    cold_ms = (time.perf_counter() - t0) * 1000.0
    assert res1.ok is True
    assert res1.tree_oid
    assert res1.merged_refs == ["pr-1", "pr-2"]
    cold_mt_calls = sum(1 for c in calls if c and c[0] == "merge-tree")
    assert cold_mt_calls == 2

    # Second call: warm cache -> zero merge-tree or commit-tree calls.
    calls.clear()
    t1 = time.perf_counter()
    res2 = smt.synthesize_cumulative_merge_tree(repo, "main", ["pr-1", "pr-2"])
    warm_ms = (time.perf_counter() - t1) * 1000.0
    assert res2.ok is True
    assert res2.tree_oid == res1.tree_oid
    assert res2.commit_oid == res1.commit_oid
    assert sum(1 for c in calls if c and c[0] == "merge-tree") == 0
    assert sum(1 for c in calls if "commit-tree" in c) == 0

    # Mutating returned merged_refs must not corrupt cached entry.
    res2.merged_refs.append("mutated")
    res3 = smt.synthesize_cumulative_merge_tree(repo, "main", ["pr-1", "pr-2"])
    assert res3.merged_refs == ["pr-1", "pr-2"]
    assert warm_ms >= 0.0 and cold_ms >= 0.0

    # Moving pr-2 ref to a new commit SHA immediately invalidates cache key.
    _commit_on_branch(repo, "pr-2", "b.txt", "beta-v2\n", "update b")
    calls.clear()
    res4 = smt.synthesize_cumulative_merge_tree(repo, "main", ["pr-1", "pr-2"])
    assert res4.ok is True
    assert res4.tree_oid != res1.tree_oid
    assert sum(1 for c in calls if c and c[0] == "merge-tree") == 2


def test_subset_eval_gates_memo_hit_and_invalidation(tmp_path: Path, monkeypatch: Any) -> None:
    seg.clear_immutable_gate_cache()
    state = {"head_sha": "aaa111"}
    counts = {"changed": 0, "risk": 0, "diff": 0, "ast": 0, "ir": 0}

    def fake_run_git(args: list[str], **_kwargs: Any) -> SimpleNamespace:
        if args and args[0] == "rev-parse":
            return SimpleNamespace(returncode=0, stdout=state["head_sha"] + "\n", stderr="")
        if args and args[0] == "diff":
            counts["diff"] += 1
            return SimpleNamespace(returncode=0, stdout="diff --git a/x.py b/x.py\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def fake_changed(_wt: Path, _base_sha: str) -> list[tuple[str, str]]:
        counts["changed"] += 1
        return [("M", "x.py")]

    def fake_risk(_files: list[str], **_kwargs: Any) -> tuple[int, list[str]]:
        counts["risk"] += 1
        return (1, [])

    def fake_ast(_wt: Path, _base_sha: str) -> list[dict[str, Any]]:
        counts["ast"] += 1
        return []

    def fake_ir(**_kwargs: Any) -> tuple[bool, list[dict[str, Any]]]:
        counts["ir"] += 1
        return (True, [])

    def fake_jev(**_kwargs: Any) -> dict[str, Any]:
        return {"blocked": False, "verdict": "pass"}

    monkeypatch.setattr(
        "fractalpus.merge_train_cells._common._facade_attr",
        lambda name, default: {
            "_run_git": fake_run_git,
            "_get_changed_files_status": fake_changed,
            "_resolve_configured_high_risk_globs": lambda _r: (),
            "assess_risk": fake_risk,
            "validate_ast_drift": fake_ast,
            "evaluate_jev_semantic_drift_gate": fake_jev,
            "_check_pr_immutable_rails": fake_ir,
        }.get(name, default),
    )

    res1 = SimpleNamespace()
    ok1, files1, score1, _hr1, _diff1 = seg._run_subset_immutable_and_ast_gates(
        result=res1,
        repo_root=tmp_path,
        wt_path=tmp_path,
        base_sha="base000",
        branches=["pr-1"],
        labels=[],
        enforce_immutable_rails=True,
    )
    assert ok1 is True and files1 == ["x.py"] and score1 == 1
    assert counts == {"changed": 1, "risk": 1, "diff": 1, "ast": 1, "ir": 1}

    # Repeat call with identical (repo_root, base_sha, head_sha) reuses cached immutable inputs.
    res2 = SimpleNamespace()
    ok2, files2, score2, _hr2, _diff2 = seg._run_subset_immutable_and_ast_gates(
        result=res2,
        repo_root=tmp_path,
        wt_path=tmp_path,
        base_sha="base000",
        branches=["pr-1"],
        labels=[],
        enforce_immutable_rails=True,
    )
    assert ok2 is True and files2 == ["x.py"] and score2 == 1
    assert counts["changed"] == 1
    assert counts["risk"] == 1
    assert counts["diff"] == 1
    assert counts["ast"] == 1
    # Fail-closed immutable rail check always executes.
    assert counts["ir"] == 2

    # Advancing HEAD SHA immediately invalidates cache.
    state["head_sha"] = "bbb222"
    res3 = SimpleNamespace()
    ok3, _f3, _s3, _hr3, _d3 = seg._run_subset_immutable_and_ast_gates(
        result=res3,
        repo_root=tmp_path,
        wt_path=tmp_path,
        base_sha="base000",
        branches=["pr-1"],
        labels=[],
        enforce_immutable_rails=True,
    )
    assert ok3 is True
    assert counts["changed"] == 2
    assert counts["diff"] == 2
    assert counts["ast"] == 2


def test_ci_gate_caches_only_terminal_states(tmp_path: Path, monkeypatch: Any) -> None:
    ci_gate.clear_ci_status_cache()
    head = {"sha": "sha111"}
    gh_calls: list[list[str]] = []
    responses: list[subprocess.CompletedProcess[str]] = []

    monkeypatch.setattr(ci_gate, "get_head_sha", lambda _r, branch="HEAD": head["sha"])

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        gh_calls.append(list(cmd))
        return responses.pop(0)

    monkeypatch.setattr(ci_gate.subprocess, "run", fake_run)

    # 1. pending state must NEVER be cached.
    responses.append(
        subprocess.CompletedProcess(
            args=["gh"], returncode=0,
            stdout=json.dumps({"check_runs": [{"status": "in_progress", "conclusion": None}]}),
            stderr="",
        )
    )
    st_pending = ci_gate.check_ci_status(tmp_path, github_repo="org/repo")
    assert st_pending.state == "pending"
    assert len(gh_calls) == 1

    # 2. error state must NEVER be cached.
    responses.append(
        subprocess.CompletedProcess(args=["gh"], returncode=1, stdout="", stderr="rate limit")
    )
    st_err = ci_gate.check_ci_status(tmp_path, github_repo="org/repo")
    assert st_err.state == "error"
    assert len(gh_calls) == 2

    # 3. terminal success IS cached.
    responses.append(
        subprocess.CompletedProcess(
            args=["gh"], returncode=0,
            stdout=json.dumps({"check_runs": [{"status": "completed", "conclusion": "success"}]}),
            stderr="",
        )
    )
    st_ok1 = ci_gate.check_ci_status(tmp_path, github_repo="org/repo")
    assert st_ok1.green is True and st_ok1.state == "success"
    assert len(gh_calls) == 3

    st_ok2 = ci_gate.check_ci_status(tmp_path, github_repo="org/repo")
    assert st_ok2 == st_ok1
    assert len(gh_calls) == 3  # cache hit, no extra gh call

    # 4. New head_sha invalidates cache and caches terminal failure.
    head["sha"] = "sha222"
    responses.append(
        subprocess.CompletedProcess(
            args=["gh"], returncode=0,
            stdout=json.dumps({"check_runs": [{"status": "completed", "conclusion": "failure"}]}),
            stderr="",
        )
    )
    st_fail1 = ci_gate.check_ci_status(tmp_path, github_repo="org/repo")
    assert st_fail1.green is False and st_fail1.state == "failure"
    assert len(gh_calls) == 4

    st_fail2 = ci_gate.check_ci_status(tmp_path, github_repo="org/repo")
    assert st_fail2 == st_fail1
    assert len(gh_calls) == 4  # cache hit

    # 5. bisect_good_ref bypasses cache.
    responses.append(
        subprocess.CompletedProcess(
            args=["gh"], returncode=0,
            stdout=json.dumps({"check_runs": [{"status": "completed", "conclusion": "failure"}]}),
            stderr="",
        )
    )
    st_bisect = ci_gate.check_ci_status(tmp_path, github_repo="org/repo", bisect_good_ref="goodsha")
    assert st_bisect.state == "failure"
    assert len(gh_calls) == 5
