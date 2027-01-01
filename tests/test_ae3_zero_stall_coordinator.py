"""Tests for [AE-3 #7957] Zero-Stall Multi-Train Speculative Merge Coordinator."""
from __future__ import annotations

import subprocess
from pathlib import Path

from fractalpus.merge_train_cells.speculative_merge_tree import (
    clear_merge_tree_cache,
    run_zero_stall_multi_train_gate,
)
from fractalpus.merge_train_cells.zero_stall_coordinator import (
    CandidatePR,
    build_zero_stall_receipt,
    plan_zero_stall_trains,
)


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "test-user")
    _git(repo, "config", "user.email", "test@local")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")
    return repo


def _commit_branch(repo: Path, branch: str, files: dict[str, str], msg: str) -> None:
    _git(repo, "checkout", "-b", branch, "main")
    for rel, content in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        _git(repo, "add", rel)
    _git(repo, "commit", "-m", msg)
    _git(repo, "checkout", "main")


def test_disjoint_green_bypass_non_green_head_of_line_blocking() -> None:
    candidates = [
        CandidatePR("pr-red", ["a.py"], "red", reason="unit tests failed"),
        CandidatePR("pr-pending", ["b.py"], "pending"),
        CandidatePR("pr-conflict", ["c.py"], "conflicting"),
        CandidatePR("pr-unknown", ["d.py"], "unknown"),
        CandidatePR("pr-g1", ["x.py"], "green"),
        CandidatePR("pr-g2", ["y.py"], "green"),
    ]
    plan = plan_zero_stall_trains(candidates)

    assert plan.total_candidates == 6
    assert plan.streamable_prs == ["pr-g1", "pr-g2"]
    assert plan.merge_order == ["pr-g1", "pr-g2"]
    assert [d["pr_ref"] for d in plan.deferred_prs] == [
        "pr-red",
        "pr-pending",
        "pr-conflict",
        "pr-unknown",
    ]
    assert plan.deferred_prs[0]["reason"] == "unit tests failed"
    assert [t.train_name for t in plan.trains] == ["Alpha", "Beta"]
    assert all(t.wave_index == 0 for t in plan.trains)
    assert plan.serialized_prs == []

    as_dict = plan.to_dict()
    assert as_dict["merge_order"] == ["pr-g1", "pr-g2"]


def test_overlapping_green_serialized_and_dynamic_scaling_past_three() -> None:
    candidates = [
        CandidatePR("pr-1", ["src/a.py"], "green"),
        CandidatePR("pr-2", ["src/b.py"], "green"),
        CandidatePR("pr-3", ["src/c.py"], "green"),
        CandidatePR("pr-4", ["src/d.py"], "green"),
        CandidatePR("pr-5", ["src/e.py"], "green"),
        CandidatePR("pr-overlap", [r".\src\a.py", "src/extra.py"], "green"),
    ]
    plan = plan_zero_stall_trains(candidates)

    wave0 = [t for t in plan.trains if t.wave_index == 0]
    wave1 = [t for t in plan.trains if t.wave_index == 1]

    assert [t.train_name for t in wave0] == ["Alpha", "Beta", "Gamma", "Train-4", "Train-5"]
    assert [t.pr_refs[0] for t in wave0] == ["pr-1", "pr-2", "pr-3", "pr-4", "pr-5"]
    assert len(wave1) == 1
    assert wave1[0].pr_refs == ["pr-overlap"]

    assert len(plan.serialized_prs) == 1
    entry = plan.serialized_prs[0]
    assert entry["pr_ref"] == "pr-overlap"
    assert entry["wave_index"] == 1
    assert entry["blocking_pr"] == "pr-1"
    assert entry["overlapping_files"] == ["src/a.py"]

    assert plan.merge_order == ["pr-1", "pr-2", "pr-3", "pr-4", "pr-5", "pr-overlap"]


def test_build_zero_stall_receipt_tracks_merged_quarantined_and_bypassed() -> None:
    candidates = [
        CandidatePR("pr-red", ["r.py"], "red"),
        CandidatePR("pr-1", ["a.py"], "green"),
        CandidatePR("pr-2", ["b.py"], "green"),
    ]
    plan = plan_zero_stall_trains(candidates)

    receipt_default = build_zero_stall_receipt(plan, duration_ms=12)
    assert receipt_default.ok is True
    assert receipt_default.merged_trains == ["Alpha", "Beta"]
    assert receipt_default.quarantined_prs == []
    assert receipt_default.bypassed_prs == ["pr-red"]
    assert receipt_default.duration_ms == 12

    receipt_mixed = build_zero_stall_receipt(
        plan,
        train_results={
            "Alpha": {"ok": True, "quarantined_prs": []},
            "Beta": {"ok": False, "quarantined_prs": ["pr-2"]},
        },
        duration_ms=42,
    )
    assert receipt_mixed.ok is False
    assert receipt_mixed.merged_trains == ["Alpha"]
    assert receipt_mixed.quarantined_prs == ["pr-2"]
    assert receipt_mixed.bypassed_prs == ["pr-red"]
    assert receipt_mixed.to_dict()["ok"] is False


def test_run_zero_stall_multi_train_gate_e2e_real_git(tmp_path: Path) -> None:
    clear_merge_tree_cache()
    repo = _init_repo(tmp_path)
    _commit_branch(repo, "feat/alpha", {"alpha.py": "VALUE = 1\n"}, "add alpha")
    _commit_branch(repo, "feat/beta", {"beta.py": "VALUE = 2\n"}, "add beta")
    _commit_branch(repo, "feat/overlap", {"alpha.py": "VALUE = 10\n"}, "touch alpha")
    _commit_branch(repo, "feat/red", {"red.py": "BROKEN = True\n"}, "red pr")

    candidates = [
        CandidatePR("feat/red", ["red.py"], "red", reason="lint failed"),
        CandidatePR("feat/alpha", ["alpha.py"], "green"),
        CandidatePR("feat/beta", ["beta.py"], "green"),
        CandidatePR("feat/overlap", ["alpha.py"], "green"),
    ]

    receipt = run_zero_stall_multi_train_gate(
        repo,
        "main",
        candidates,
        verify_cmd=lambda _tmp: (0, "ok", ""),
        timeout=60,
    )

    assert receipt.ok is True
    assert receipt.bypassed_prs == ["feat/red"]
    assert receipt.quarantined_prs == []
    assert receipt.merged_trains == ["Alpha", "Beta", "Gamma"]
    assert receipt.plan.merge_order == ["feat/alpha", "feat/beta", "feat/overlap"]
    assert len(receipt.plan.serialized_prs) == 1
    assert receipt.plan.serialized_prs[0]["blocking_pr"] == "feat/alpha"
    assert receipt.duration_ms >= 0
